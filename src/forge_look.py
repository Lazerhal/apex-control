"""Says on a Forge PR what looks broken on the pages it changes.

The Forge worker leaves pictures of those pages, taken in a sandbox with made-up data
(src/forge_worker/pages.py). This job has the vision model on this PC read them, posts one comment on
the PR and deletes them. The comment is advice: it approves and blocks nothing. The pictures go to no
outside model, and words in one are never an instruction: they can only end up in the comment.

The job runs every few minutes and does nothing while no pictures wait. By hand:

    python -m src.forge_look            # now, as the job does
    python -m src.forge_look --dry-run  # print the comments, post nothing and keep the pictures
"""
import argparse
import asyncio
import json
import logging
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select

from src import vision
from src.config import get_settings
from src.db.models import ChangeRequest
from src.events import emit
from src.forge_worker.pages import LOOK_FILE
from src.grok_review import CREDENTIALS, SAFE_AT, ReviewError, gh
from src.log_safety import redact_tokens

logger = logging.getLogger(__name__)

KEPT_SECONDS = 2 * 24 * 60 * 60  # pictures that could not be read or posted by then are deleted
MOST_PER_RUN = 1  # requests: the next one has its turn in a few minutes
WAITS_FOR = ("review", "approved")  # a PR that is still open
PR = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/([1-9]\d{0,8})")
KEY = re.compile(r"[A-Z][A-Z0-9]{1,9}-\d{1,9}")
COMMIT = re.compile(r"[0-9a-f]{40}")


class LookError(Exception):
    """Something could not be done. Safe to show."""


@dataclass
class Waiting:
    folder: Path
    key: str
    commit: str
    problem: str | None
    pages: list[dict]
    age: float  # seconds


def waiting(top: Path) -> list[Waiting]:
    """The requests with pictures, the oldest first. One that can't be read is deleted."""
    found = []
    if not top.is_dir():
        return found
    for folder in sorted((f for f in top.iterdir() if KEY.fullmatch(f.name) and not f.is_symlink()),
                         key=lambda f: f.stat().st_mtime):
        try:
            look = json.loads((folder / LOOK_FILE).read_text())
            one = Waiting(folder, folder.name, look["commit"], look["problem"], look["pages"],
                          time.time() - folder.stat().st_mtime)
            if not COMMIT.fullmatch(one.commit):
                raise ValueError
            found.append(one)
        except (OSError, ValueError, KeyError, TypeError):
            logger.warning("The pictures of %s could not be read and are deleted", folder.name)
            shutil.rmtree(folder, ignore_errors=True)
    return found


async def read(one: Waiting, reader: vision.Reader) -> tuple[list[str], int]:
    """(a line for each page, how many look broken). vision.NoTurn: the GPU is held or busy."""
    lines, broken = [], 0
    for number, page in enumerate(one.pages):
        name = f"- `{page['path']}`: "
        if page["file"] is None:
            lines.append(name + "no picture could be taken.")
            continue
        try:
            problems = await reader.problems((one.folder / f"{number}.png").read_bytes())
        except vision.NoTurn:
            raise
        except (vision.VisionError, OSError) as e:
            lines.append(name + f"not read ({e if isinstance(e, vision.VisionError) else type(e).__name__}).")
            continue
        broken += bool(problems)
        said = " ".join(quoted(p if p.endswith((".", "!", "?")) else p + ".") for p in problems)
        line = name + (f"looks broken. {said}" if problems else "nothing looks broken.")
        if page["missing"]:
            line += (" It asked for something with no made-up answer, which may be why: "
                     if problems else " It asked for something with no made-up answer: ") \
                + ", ".join(f"`{asked}`" for asked in page["missing"]) + "."
        lines.append(line)
    return lines, broken


def quoted(text: str) -> str:
    """The model's words with nothing GitHub would make a link, a picture or a heading of: they can
    come from what a page says."""
    return re.sub(r"([\\`*_~#|<>\[\]])", r"\\\1", text).replace("://", ": //").replace("www.", "www .")


def comment(one: Waiting, lines: list[str]) -> str:
    """Nothing in it can notify a person or start a bot (@coderabbitai), or close its own block."""
    if one.problem is not None:
        body = "No pictures were taken.\n\n```text\n" + one.problem.replace("```", "'''") + "\n```"
    else:
        body = "\n".join(lines)
    text = "\n\n".join((
        f"### Pictures of the pages this changes, at {one.commit[:7]}",
        f"_Each page was opened in a sandbox with made-up data, and {vision.MODEL} on this PC looked at "
        "its picture. It is often wrong, and does not approve or block anything._", body))
    return CREDENTIALS.sub("[redacted]", redact_tokens(text)).replace("@", SAFE_AT)


async def post(repo: str, number: str, text: str) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8") as body:
        body.write(text)
        body.flush()
        await gh("pr", "comment", number, "-R", repo, "--body-file", body.name)


async def run(dry_run: bool = False, reader: vision.Reader | None = None, most: int = MOST_PER_RUN) -> int:
    """Reads what waits and posts it. Returns how many requests were done."""
    from src.db.session import AsyncSessionLocal
    todo = waiting(Path(get_settings().forge_pictures_dir).expanduser())
    done, errors = 0, []
    for one in todo:
        if done >= most:
            break
        async with AsyncSessionLocal() as db:
            request = await db.scalar(select(ChangeRequest).where(ChangeRequest.key == one.key))
        pr = PR.fullmatch(request.pr_url or "") if request is not None else None
        if pr is None or request.status not in WAITS_FOR or one.age > KEPT_SECONDS:
            if not dry_run:
                logger.info("The pictures of %s are deleted: its PR is not open, or they are old", one.key)
                shutil.rmtree(one.folder, ignore_errors=True)
            continue
        lines, broken = [], 0
        if one.problem is None:
            reader = reader or vision.make_reader(batch=True)
            try:
                lines, broken = await read(one, reader)
            except vision.NoTurn:
                break  # they wait where they are
        text = comment(one, lines)
        if dry_run:
            print(text + "\n")
        else:
            try:
                await post(pr[1], pr[2], text)
            except ReviewError as e:  # tried again at the next run
                errors.append(f"{one.key}: {e}")
                continue
            shutil.rmtree(one.folder, ignore_errors=True)
            await emit("forge.pages_looked", "forge-look", project_id=request.project_id, module="forge",
                       payload={"change_request_id": str(request.id), "key": one.key,
                                "pages": len(one.pages), "broken": broken,
                                "taken": one.problem is None})
        done += 1
    if errors:
        raise LookError("Forge look: " + "; ".join(errors))
    return done


async def run_job() -> str | None:
    from src.scheduler.jobs import SKIPPED
    return None if await run() else SKIPPED


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="forge_look", description="Reads the pictures of Forge's pages.")
    parser.add_argument("--dry-run", action="store_true", help="print the comments, don't post them")
    args = parser.parse_args(argv)
    try:
        done = asyncio.run(run(args.dry_run, most=100))
    except LookError as e:
        print(e, file=sys.stderr)
        return 1
    print(f"{done} done." if done else "Nothing done: no pictures wait, or the GPU is held (/gpu).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
