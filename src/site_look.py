"""Oracle looks at the projects' live pages once a day, as a visitor would, and says when one looks
broken: an error, a blank page, pictures that did not load, words over other words.

The pages are each live project's Live URL, and those in SITE_LOOK_PAGES. Each is opened by a Chrome
with no login (src/browser.py), and the picture is read by the vision model on this PC
(src/vision.py). It is not kept, and goes to no outside model.

A small model can see things that aren't there, so a page is looked at twice, some time apart, and
only one that looks broken both times gets a finding (Findings page, /recommend). It is one finding a
page, brought up to date by later looks and marked quiet once the page looks fine again. A page that
answers with an error (404, 500) twice gets one too, without a picture. Nothing is changed on a site,
and nothing a page says is an instruction: its words can only end up in the text of a finding.

Off until LOOK_BROWSER is set. By hand, saving nothing:

    python -m src.site_look                          # every page, and what it would find
    python -m src.site_look --page https://example.com --keep shot.png
"""
import argparse
import asyncio
import logging
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from sqlalchemy import select

from src import browser, vision
from src.config import get_settings
from src.db.models import Project, ProjectStage, not_parked
from src.findings_ingest.sources import Draft, clean
from src.service_ingest.targets import pairs

logger = logging.getLogger(__name__)

SOURCE = "oracle"
MOST_PAGES = 25
RUN_SECONDS = 25 * 60   # then the rest waits for the next day (the job has 45 minutes)
AGAIN_SECONDS = 20      # between the two looks at a page that looked broken
ANSWER_SECONDS = 20
# What a server says when the page itself is gone or failing. Any other answer is for the picture:
# 403 and 429 are often only a wall against programs
GONE = {404: "is not found (404)", 410: "is gone (410)"}
NO_ANSWER = "does not answer"


@dataclass(frozen=True)
class Page:
    key: str
    url: str

    @property
    def ref(self) -> str:
        # In brackets, so one address is never the start of another's
        return f"{SOURCE} look <{self.url}>"


@dataclass
class Looked:
    drafts: list[Draft] = field(default_factory=list)
    fine: list[Page] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    left: int = 0          # not looked at: no time, or the GPU was held

    def covered(self) -> list[tuple[str, str]]:
        return [(page.key, page.ref) for page in self.fine]


async def pages(db, settings) -> tuple[list[Page], list[str]]:
    """What to look at, and what is wrong with the settings, in words."""
    rows = (await db.execute(select(Project.key, Project.live_url).where(
        Project.deleted_at.is_(None), not_parked(), Project.stage != ProjectStage.retired.value,
        Project.key.is_not(None), Project.live_url.is_not(None)).order_by(Project.key))).all()
    wrong = []
    found = [Page(key, url) for key, live in rows if (url := browser.public_page(live))]
    for key, item in pairs(settings.site_look_pages):
        url = browser.public_page(item)
        if url and key:
            found.append(Page(key.upper(), url))
        else:
            wrong.append(f"SITE_LOOK_PAGES: {clean(key, 10) or 'an entry'} has no address of a page "
                         "on the internet (KEY=https://example.com/page)")
    return list(dict.fromkeys(found))[:MOST_PAGES], wrong


async def answer(client: httpx.AsyncClient, url: str) -> str | None:
    """What is wrong with the server's own answer, or None when the page can be looked at."""
    try:
        async with client.stream("GET", url) as response:
            status, ended_at = response.status_code, str(response.url)
    except httpx.HTTPError as e:
        logger.info("A page did not answer: %s", type(e).__name__)
        return NO_ANSWER
    if browser.public_page(ended_at) is None:  # the browser would follow it there
        raise browser.BrowserError("the page sends its visitors to an address that is not on the "
                                   "internet")
    return f"answers with an error ({status})" if status >= 500 else GONE.get(status)


def draft(page: Page, problems: list[str], seen: bool) -> Draft:
    """seen: the model saw it in a picture; else it is what the server answered."""
    address = clean(page.url, 120)
    if not seen:
        return Draft(
            source=SOURCE, project_key=page.key, ref=page.ref, type="bug-fix", severity="high",
            title=clean(f"{address} {problems[0]}", 200),
            rationale=f"Oracle opened the page twice and both times it {problems[0]}.",
            signals=[f"The page {problems[0]}"], suggested_action=f"Open {address} and fix it.",
            expected_benefit="Visitors get the page")
    return Draft(
        source=SOURCE, project_key=page.key, ref=page.ref, type="bug-fix", severity="medium",
        title=clean(f"{address} looks broken: {problems[0]}", 200),
        rationale="Oracle took a picture of the page twice, and the vision model on this PC saw "
                  "something broken both times. It can be wrong: open the page to see for yourself.",
        signals=[f"Seen: {problem}" for problem in problems],
        suggested_action=f"Open {address} and look for: {problems[0]} If the page is right as it is, "
                         "mark this finding rejected and it stays away.",
        expected_benefit="Visitors see a page that works")


async def look(todo: list[Page], program: str, reader: vision.Reader, client: httpx.AsyncClient,
               take=browser.take, sleep=asyncio.sleep, clock=time.monotonic) -> Looked:
    out, silent, answered = Looked(), [], False
    failed: dict[str, list[str]] = {}  # what went wrong: whose pages
    started = clock()

    async def once(page: Page) -> tuple[list[str], bool]:
        """(what is wrong, whether it was seen in a picture)"""
        nonlocal answered
        said = await answer(client, page.url)
        answered = answered or said != NO_ANSWER
        return ([said], False) if said else (await reader.problems(await take(program, page.url)), True)

    for number, page in enumerate(todo):
        if clock() - started > RUN_SECONDS:
            out.left = len(todo) - number
            break
        try:
            problems, seen = await once(page)
            if problems:
                await sleep(AGAIN_SECONDS)
                problems, seen = await once(page)
        except vision.NoTurn:
            out.left = len(todo) - number
            break
        except (browser.BrowserError, vision.VisionError) as e:
            failed.setdefault(str(e), []).append(page.key)
            continue
        if not problems:
            out.fine.append(page)
        elif problems == [NO_ANSWER]:
            silent.append(page)
        else:
            out.drafts.append(draft(page, problems, seen))
    out.errors = [f"{', '.join(dict.fromkeys(keys))}: {why}" for why, keys in failed.items()]
    if answered:
        out.drafts += [draft(page, [NO_ANSWER], False) for page in silent]
    elif silent:  # not one page answered: it is this PC's own connection, not the sites
        out.errors.append("no page answered, so this PC may be offline")
    return out


def make_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(follow_redirects=True, timeout=ANSWER_SECONDS, trust_env=False,
                             headers={"User-Agent": "Mozilla/5.0 (compatible; APEX page check)"})


class SiteLookError(Exception):
    """Some page could not be looked at. Safe to show."""


async def run_job() -> str | None:
    from src.db.session import AsyncSessionLocal
    from src.findings_ingest.store import save
    from src.scheduler.jobs import SKIPPED
    settings = get_settings()
    if not settings.look_browser.strip():
        return SKIPPED
    if browser.find(settings.look_browser) is None:
        raise SiteLookError("Site look: LOOK_BROWSER names no program on this PC")
    async with AsyncSessionLocal() as db:
        todo, errors = await pages(db, settings)
    if not todo and not errors:
        return SKIPPED
    async with make_client() as client:
        found = await look(todo, settings.look_browser, vision.make_reader(batch=True), client)
    async with AsyncSessionLocal() as db:
        counts = await save(db, found.drafts, covered=found.covered(),
                            keys_read=[page.key for page in todo], made_by="site-look")
    if counts["unknown_projects"]:
        errors.append("SITE_LOOK_PAGES: no live project with the key "
                      + ", ".join(counts["unknown_projects"]))
    logger.info("Site look: %d fine, %d broken, %d left for another day", len(found.fine),
                len(found.drafts), found.left)
    if errors := errors + found.errors:
        raise SiteLookError("Site look: " + "; ".join(errors))
    return SKIPPED if found.left == len(todo) else None


# ── By hand ───────────────────────────────────────────────────────

async def _main(args) -> int:
    settings = get_settings()
    if browser.find(settings.look_browser) is None:
        print("LOOK_BROWSER names no program on this PC (README: Oracle looks at the live pages)",
              file=sys.stderr)
        return 1
    reader = vision.make_reader()
    if args.page:
        try:
            picture = await browser.take(settings.look_browser, args.page)
            if args.keep:
                Path(args.keep).expanduser().write_bytes(picture)
                print(f"Picture kept in {args.keep}")
            problems = await reader.problems(picture)
        except (browser.BrowserError, vision.VisionError, OSError) as e:
            print(e, file=sys.stderr)
            return 1
        print("\n".join(problems) or "Nothing looks broken.")
        return 0
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        todo, errors = await pages(db, settings)
    async with make_client() as client:
        found = await look(todo, settings.look_browser, reader, client)
    for page in found.fine:
        print(f"{page.key} {page.url}: fine")
    for item in found.drafts:
        print(f"{item.project_key} {item.title}\n  " + "\n  ".join(item.signals))
    if found.left:
        print(f"{found.left} not looked at: out of time, or the GPU is held (/gpu)")
    for error in errors + found.errors:
        print(f"Could not look: {error}", file=sys.stderr)
    print("Nothing was saved.")
    return 1 if errors or found.errors else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="site_look", description="Looks at the projects' live pages. Saves no finding.")
    parser.add_argument("--page", help="only this page, once")
    parser.add_argument("--keep", help="with --page: write the picture to this file")
    args = parser.parse_args(argv)
    if args.keep and not args.page:
        parser.error("--keep needs --page")
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
