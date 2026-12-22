"""A first-pass review of an apex-control pull request by the local model, posted as one PR comment.

    .venv/bin/python -m src.local_review 56            # review PR #56 and post the comment
    .venv/bin/python -m src.local_review 56 --dry-run  # print the comment instead

The diff goes to the model named "local" in LiteLLM (qwen3:14b on this PC's GPU), never to an
outside one, so it costs nothing and takes minutes. A diff larger than one question holds is
reviewed in parts, a few files at a time. Like the Grok review, this only ever adds a comment: it
cannot approve, block or merge, and the findings are advice to check, not facts.

Run it from the live folder: it needs APEX's settings for LiteLLM's key, and logs each question in
model_runs.
"""
import argparse
import asyncio
import re
import sys
import tempfile
from dataclasses import dataclass, field

from src import llm
from src.config import get_settings
from src.forge_worker.runner import cut_text
from src.grok_review import (CREDENTIALS, MAX_REVIEW, REPO, SAFE_AT, ReviewError, build_prompt,
                             check_pr, gh, one_session, read_pr, select_files)
from src.log_safety import redact_tokens

MODEL = "local"
# num_ctx is 16,384 tokens for "local" (infra/litellm/app/config.yaml), and Ollama drops the start
# of a longer question without saying so. The prompt (under 1,000 tokens) and an answer of
# MAX_ANSWER_TOKENS leave about 14,000 tokens for the diff. Dense code can be 2.5 characters a
# token, so a part is at most 28,000 characters (11,200 tokens at that rate)
PART = 28_000
MAX_PARTS = 6
NO_FINDINGS = "No problems found."
# What the local model gets wrong most when it sees only part of a file
SYSTEM = """You review code changes. You see only a diff, so most of each file is not shown.
- Never report a missing import, an undefined name or a missing definition: assume everything the \
diff uses exists unless the diff itself removes it.
- Report only what the added lines (starting with +) get wrong, and only when you are sure.
- Each finding names a line that is in the diff.
- No more than 5 findings. Fewer real ones are better than many guesses."""


@dataclass
class Parts:
    parts: list[str] = field(default_factory=list)
    too_large: list[str] = field(default_factory=list)  # generated, or larger than a part
    over: list[str] = field(default_factory=list)       # past the last part


def parts_of(diff: str, size: int | None = None, limit: int | None = None) -> Parts:
    """The diff in at most limit parts of whole files, each at most size characters, and the
    names of the files left out."""
    size, limit = size or PART, limit or MAX_PARTS
    result = Parts()
    for file in re.split(r"(?m)^(?=diff --git )", diff):
        if not file.strip():
            continue
        if not select_files(file, size)[0]:
            result.too_large += select_files(file, 0)[1]
        elif result.parts and len(result.parts[-1]) + len(file) <= size:
            result.parts[-1] += file
        elif len(result.parts) < limit:
            result.parts.append(file)
        else:
            result.over += select_files(file, 0)[1]
    return result


def findings(answer: str) -> list[str]:
    """The findings of one answer: its bullets or numbered lines, each with the indented lines
    under it. An answer in another shape is kept whole, so that it is never shown as having found
    nothing."""
    text = answer.strip()
    found = []
    for line in text.splitlines():
        if re.match(r"\s*(?:[-*]|\d+[.)]) \*\*", line):
            found.append(line.rstrip())
        elif found and line.strip() and line[:1].isspace():  # the finding goes on
            found[-1] += "\n" + line.rstrip()
    if found or not text or text.rstrip(".") == NO_FINDINGS.rstrip("."):
        return found
    return [text]


def _names(names: list[str]) -> str:
    more = f" and {len(names) - 30} more" if len(names) > 30 else ""
    # A file's name can hold a token too
    return ", ".join(f"`{CREDENTIALS.sub('[redacted]', redact_tokens(name))}`"
                     for name in names[:30]) + more


def build_comment(found: list[str], commit: str, model: str, parts: Parts) -> str:
    """Hides credentials, and makes sure no @ can notify a person or start a bot (@coderabbitai)."""
    text = "\n".join(found) if found else NO_FINDINGS
    text = CREDENTIALS.sub("[redacted]", redact_tokens(text.replace(SAFE_AT, "@")))
    text = cut_text(text, MAX_REVIEW)
    how = f" in {len(parts.parts)} parts" if len(parts.parts) > 1 else ""
    sections = [f"### Local review of {commit[:7]}",
                f"_First-pass review by {model} on this PC, which saw only the diff{how}. "
                "It is often wrong, and does not approve or block anything._", text]
    if parts.too_large:
        sections.append(f"Not reviewed (generated, or too large): {_names(parts.too_large)}")
    if parts.over:
        sections.append(f"Not reviewed (past the limit of {MAX_PARTS} parts): {_names(parts.over)}")
    return "\n\n".join(sections).replace("@", SAFE_AT)


async def review(number: int, dry_run: bool = False, model: llm.RoutedModel | None = None) -> str:
    """Reviews the PR and posts the comment. Returns the comment's URL, or with dry_run its text."""
    # The same PRs as the Grok review: open, from this repo's own branches, by its own authors. The
    # diff stays on this PC, so unlike there the repo need not be public
    visibility = "PUBLIC"
    pr = await read_pr(number)
    check_pr(pr, visibility)
    parts = parts_of(await gh("pr", "diff", str(number), "-R", REPO))
    # The diff must be the commit the comment names
    if (await read_pr(number))["headRefOid"] != pr["headRefOid"]:
        raise ReviewError("The PR got a new commit just now. Run this again.")
    if not parts.parts:
        named = f" ({_names(parts.too_large)})" if parts.too_large else ""
        raise ReviewError(f"There is nothing to review: the diff is empty, generated or too large{named}.")
    if model is None:
        # Batch work on the GPU: a hold (/gpu) stops it at once, rather than after a long wait
        model = llm.RoutedModel(MODEL, get_settings().litellm_apex_key, session_factory=one_session,
                                gpu_stop_on_hold=True)
    found = []
    for part in parts.parts:
        try:
            answer = await model.complete(SYSTEM, build_prompt(part),
                                          task_type="local.review", sensitive=True)
        except llm.GpuHeldError:
            raise  # the overnight batch leaves the rest for the next night
        except llm.ProviderError as e:
            raise ReviewError(f"The local model gave no review: {e}") from None
        found += findings(answer)
    comment = build_comment(found, pr["headRefOid"], model.model, parts)
    # The PR may be closed by now, or have new commits
    now = await read_pr(number)
    check_pr(now, visibility)
    if now["headRefOid"] != pr["headRefOid"]:
        comment += f"\n\nNot reviewed: newer commits, up to {now['headRefOid'][:7]}"
    if dry_run:
        return comment
    with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8") as body:
        body.write(comment)
        body.flush()
        return (await gh("pr", "comment", str(number), "-R", REPO, "--body-file", body.name)).strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="local_review",
                                     description="The local model's review of a PR, as a comment.")
    parser.add_argument("pr", type=int, help=f"PR number in {REPO}")
    parser.add_argument("--dry-run", action="store_true", help="print the comment, don't post it")
    args = parser.parse_args(argv)
    try:
        print(asyncio.run(review(args.pr, args.dry_run)))
    except (ReviewError, llm.GpuHeldError) as e:
        print(f"No review: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
