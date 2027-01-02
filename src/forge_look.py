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
import contextlib
import fcntl
import itertools
import json
import logging
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

from src import vision
from src.config import get_settings
from src.db.models import ChangeRequest, Project
from src.events import emit
from src.forge_worker.pages import LOOK_FILE
from src.grok_review import CREDENTIALS, SAFE_AT, ReviewError, gh
from src.log_safety import redact_tokens

logger = logging.getLogger(__name__)

KEPT_SECONDS = 2 * 24 * 60 * 60  # pictures that could not be read or posted by then are deleted
MOST_PER_RUN = 1  # requests: the next one has its turn in a few minutes
WAITS_FOR = ("review", "approved")  # a PR that is still open
PR = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/([1-9]\d{0,8})")
FOLDER = re.compile(r"([A-Z][A-Z0-9]{1,9}-\d{1,9})\.(\d{1,20})")  # the request, and when: a later one is newer
COMMIT = re.compile(r"[0-9a-f]{40}")


class LookError(Exception):
    """Something could not be done. Safe to show."""


@dataclass
class Waiting:
    folder: Path
    key: str
    pr: str
    commit: str
    problem: str | None
    pages: list[dict]
    left_out: list[str]
    taken_at: float

    @property
    def said(self) -> Path:
        """The comment once the pictures were read, kept until it is posted."""
        return self.folder / "said.json"

    def newest(self) -> bool:
        """Not when the request was built once more since: those pictures get the comment."""
        mine = int(FOLDER.fullmatch(self.folder.name)[2])
        return not any((found := FOLDER.fullmatch(other.name)) and int(found[2]) > mine
                       for other in self.folder.parent.glob(f"{self.key}.*"))

    def later(self) -> None:
        """Behind the others: one that keeps failing must not hold them up."""
        (self.folder / LOOK_FILE).touch()


def waiting(top: Path, dry_run: bool = False) -> list[Waiting]:
    """The requests with pictures, the one tried longest ago first. One that can't be read is
    deleted, but in a dry run."""
    found = []
    if not top.is_dir():
        return found
    for folder in (f for f in top.iterdir() if FOLDER.fullmatch(f.name) and not f.is_symlink()):
        try:
            look = json.loads((folder / LOOK_FILE).read_text())
            one = Waiting(folder, FOLDER.fullmatch(folder.name)[1], look["pr"], look["commit"],
                          look["problem"], look["pages"], look["left_out"], float(look["taken_at"]))
            if not COMMIT.fullmatch(one.commit):
                raise ValueError
            found.append(((folder / LOOK_FILE).stat().st_mtime, one.key, one))
        except (OSError, ValueError, KeyError, TypeError):
            if not dry_run:
                logger.warning("The pictures of %s could not be read and are deleted", folder.name)
                shutil.rmtree(folder, ignore_errors=True)
    return [one for *_, one in sorted(found, key=lambda item: item[:2])]


async def looked(one: Waiting, number: int, reader: vision.Reader, dry_run: bool) -> list[str] | None:
    """What looks broken on this picture, or None when the model can't tell. Kept, so that a hold
    halfway doesn't have the pages before it read again."""
    kept = one.folder / f"{number}.json"
    try:
        return json.loads(kept.read_text())["problems"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        problems = await reader.problems((one.folder / f"{number}.png").read_bytes())
    except vision.Unclear:
        problems = None
    if not dry_run:
        kept.write_text(json.dumps({"problems": problems}))
    return problems


async def read(one: Waiting, reader: vision.Reader, dry_run: bool) -> tuple[list[str], int]:
    """(a line for each page, how many look broken). vision.NoTurn: the GPU is held or busy.
    LookError: not one picture was read, so the model is away rather than a picture odd."""
    lines, broken, read_any, why = [], 0, False, ""
    for number, page in enumerate(one.pages):
        name = f"- `{page['path']}`: "
        if page["file"] is None:
            lines.append(name + "no picture could be taken.")
            continue
        try:
            problems = await looked(one, number, reader, dry_run)
        except vision.NoTurn:
            raise
        except (vision.VisionError, OSError) as e:
            why = str(e) if isinstance(e, vision.VisionError) else type(e).__name__
            lines.append(name + f"not read ({why}).")
            continue
        read_any = True
        if problems is None:  # the picture is odd, the model is not away
            lines.append(name + "the model could not tell whether it looks broken.")
            continue
        broken += bool(problems)
        said = " ".join(quoted(p if p.endswith((".", "!", "?")) else p + ".") for p in problems)
        line = name + (f"looks broken. {said}" if problems else "nothing looks broken.")
        if page["missing"]:
            line += (" It asked for something with no made-up answer, which may be why: "
                     if problems else " It asked for something with no made-up answer: ") \
                + ", ".join(f"`{asked}`" for asked in page["missing"]) + "."
        lines.append(line)
    if why and not read_any:
        raise LookError(why)
    if one.left_out:
        lines.append("- Changed too, but not looked at: " + ", ".join(f"`{p}`" for p in one.left_out) + ".")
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


async def is_there(repo: str, number: str, text: str, since: float) -> bool:
    """Whether an earlier try got through after all: GitHub had it, and gh or this process ended before
    that was written down."""
    after = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def same(one: str) -> str:
        return "\n".join(line.rstrip() for line in one.strip().splitlines())
    for page in itertools.count(1):
        found = json.loads(await gh(
            "api", f"repos/{repo}/issues/{number}/comments?since={after}&per_page=100&page={page}"))
        if any(same(comment.get("body") or "") == same(text) for comment in found):
            return True
        if len(found) < 100:
            return False


async def said_of(one: Waiting, reader: vision.Reader | None, dry_run: bool) -> tuple[str, int]:
    """(the comment, how many pages look broken), read now or at an earlier try to post it."""
    try:
        kept = json.loads(one.said.read_text())
        return kept["text"], kept["broken"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    lines, broken = ([], 0) if one.problem is not None else \
        await read(one, reader or vision.make_reader(batch=True), dry_run)
    return comment(one, lines), broken


@contextlib.contextmanager
def alone(top: Path):
    """True while no other run, the job's or one by hand, is at these pictures: two would post the same
    comment. The lock goes with the process, however it ends."""
    if not top.is_dir():
        yield False
        return
    with (top / ".lock").open("w") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


async def run(dry_run: bool = False, reader: vision.Reader | None = None, most: int = MOST_PER_RUN) -> int:
    """Reads what waits and posts it, `most` requests at most, tried ones counted. Returns how many
    were done: none while another run is at it."""
    top = Path(get_settings().forge_pictures_dir).expanduser()
    with alone(top) as free:
        return await _run(top, dry_run, reader, most) if free else 0


async def the_request(one: Waiting) -> tuple[ChangeRequest | None, re.Match | None]:
    """(the request, its PR while that waits for a review and is the one these pictures are of)."""
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        request = await db.scalar(select(ChangeRequest).where(ChangeRequest.key == one.key))
    if request is None or request.status not in WAITS_FOR or request.pr_url != one.pr or not one.newest():
        return request, None
    return request, PR.fullmatch(one.pr)


async def still_open(one: Waiting, repo: str, number: str) -> bool:
    """Whether the comment has a place now: the model took its time, and APEX itself hears of a merge
    only later. What is here is checked last, because GitHub's answer takes a moment too."""
    return json.loads(await gh("api", f"repos/{repo}/pulls/{number}"))["state"] == "open" \
        and (await the_request(one))[1] is not None


async def left_apex(request: ChangeRequest) -> bool:
    """Whether its project was removed from APEX. Its pictures wait for it to come back, as long as any wait."""
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        return await db.scalar(select(Project.deleted_at).where(Project.id == request.project_id)) is not None


async def _run(top: Path, dry_run: bool, reader: vision.Reader | None, most: int) -> int:
    done, tried, errors, held = 0, 0, [], False
    for one in waiting(top, dry_run):
        if tried >= most:
            break
        if held and one.problem is None and not one.said.is_file():
            continue  # it needs the model
        request, pr = await the_request(one)
        if pr is None or time.time() - one.taken_at > KEPT_SECONDS:
            if not dry_run:
                logger.info("Pictures of %s are deleted: its PR is not open, or they are old", one.key)
                shutil.rmtree(one.folder, ignore_errors=True)
            continue
        if await left_apex(request):
            continue
        tried += 1
        try:
            again = one.said.is_file()
            text, broken = await said_of(one, reader, dry_run)
            if dry_run:
                print(text + "\n")
            else:
                one.said.write_text(json.dumps({"text": text, "broken": broken}))
                there = again and await is_there(pr[1], pr[2], text, one.taken_at)
                if not there and not await still_open(one, pr[1], pr[2]):  # asked last
                    shutil.rmtree(one.folder, ignore_errors=True)
                    continue
                if not there and await left_apex(request):  # while the model took its time
                    continue
                if not there:
                    await post(pr[1], pr[2], text)
        except vision.NoTurn:
            held, tried = True, tried - 1  # it waits where it is
            continue
        except Exception as e:  # whatever is wrong with one must not stop the others
            why = str(e) if isinstance(e, (LookError, ReviewError)) else type(e).__name__
            errors.append(f"{one.key}: {why}")
            if not dry_run:
                one.later()
            continue
        done += 1
        if dry_run:
            continue
        shutil.rmtree(one.folder, ignore_errors=True)
        await emit("forge.pages_looked", "forge-look", project_id=request.project_id, module="forge",
                   payload={"change_request_id": str(request.id), "key": one.key,
                            "pages": len(one.pages), "broken": broken, "taken": one.problem is None})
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
    print(f"{done} done." if done else "Nothing done: no pictures wait, the GPU is held "
          "(/gpu), or the job is at them now.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
