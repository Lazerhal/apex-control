"""Oracle looks at the projects' live pages once a day, as a visitor would, and says when one looks
broken: an error, a blank page, pictures that did not load, words over other words.

The pages are each live project's Live URL, and those in SITE_LOOK_PAGES. Each is opened by a Chrome
with no login (src/browser.py), and the picture is read by the vision model on this PC
(src/vision.py). It is not kept, and goes to no outside model.

A small model can see things that aren't there, so a page is looked at twice, some time apart, and
only one that looks broken both times gets a finding (Findings page, /recommend). A page that answers
with an error (404, 500) twice gets one of its own, without a picture. Later looks bring a finding up
to date, and it is marked quiet once the page is fine again or is not looked at any more. Nothing is
changed on a site, and nothing a page says is an instruction: its words can only end up in the text of
a finding.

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
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
from sqlalchemy import Text, and_, func, or_, select

from src import browser, vision
from src.config import get_settings
from src.db.models import Project, ProjectStage, Recommendation, not_parked
from src.findings_ingest.sources import REF_PREFIX, Draft, clean
from src.service_ingest.targets import pairs

logger = logging.getLogger(__name__)

SOURCE = "oracle"
MOST_PAGES = 25
RUN_SECONDS = 20 * 60   # then the rest waits for the next day (the job has 45 minutes)
AGAIN_SECONDS = 20      # between the two looks at a page that looked broken
ANSWER_SECONDS = 20
HOPS = 10               # redirects followed
# Asked when a page does not answer: whether the internet works from here. APEX uses it all day
ELSEWHERE = "https://api.github.com/"
# What a server says when the page itself is gone or failing. Any other answer is for the picture
GONE = {404: "is not found (404)", 410: "is gone (410)"}
NO_ANSWER = "does not answer"
# Often only a wall against programs. The picture may show the page all the same, or that wall
WALLS = (401, 403, 429)
SERVER, PICTURE = "server", "picture"  # where a problem was seen


@dataclass(frozen=True)
class Page:
    key: str
    url: str

    def ref(self, seen_in: str) -> str:
        """One finding for what the server answers and one for what a picture shows: a false alarm of
        the model's, marked rejected, must not hide a page that is down. The address is in brackets,
        so one is never the start of another's."""
        return f"{SOURCE} {'answer' if seen_in == SERVER else 'look'} <{self.url}>"


@dataclass(frozen=True)
class Seen:
    """What one look at a page came to. No problems: nothing is wrong."""
    problems: tuple[str, ...] = ()
    where: str = PICTURE
    walled: bool = False


@dataclass
class Looked:
    drafts: list[Draft] = field(default_factory=list)
    fine: list[Page] = field(default_factory=list)
    served: list[Page] = field(default_factory=list)  # the server gave the page at the last look, whatever it shows
    errors: list[str] = field(default_factory=list)
    unsure: list[str] = field(default_factory=list)   # neither fine nor a finding, in words
    left: int = 0          # not looked at: no time, or the GPU was held

    def covered(self) -> list[tuple[str, str]]:
        return [(page.key, page.ref(PICTURE)) for page in self.fine] \
            + [(page.key, page.ref(SERVER)) for page in dict.fromkeys(self.fine + self.served)]


async def pages(db, settings) -> tuple[list[Page], list[str], list[str]]:
    """What to look at, what is wrong with SITE_LOOK_PAGES, and what is left out (the Live URL of a
    project that only runs at home, the pages of a parked or retired one), both in words."""
    rows = (await db.execute(select(
        Project.key, Project.live_url,
        and_(not_parked(), Project.stage != ProjectStage.retired.value).label("active")).where(
        Project.deleted_at.is_(None), Project.key.is_not(None)).order_by(Project.key))).all()
    found, wrong, left_out = [], [], []
    active = {key.upper(): yes for key, _, yes in rows}
    for key, live, yes in rows:
        live = (live or "").strip()
        if not yes:
            continue
        if url := browser.public_page(live if "://" in live else f"https://{live}"):
            found.append(Page(key, url))
        elif live:
            left_out.append(f"{key}: its Live URL is not the address of a page on the internet")
    gone = {key.upper() for key in await db.scalars(select(Project.key).where(
        Project.deleted_at.is_not(None), Project.key.is_not(None)))}
    for key, item in pairs(settings.site_look_pages):
        url = browser.public_page(item)
        if url and key.upper() in active:
            if active[key.upper()]:
                found.append(Page(key.upper(), url))
            else:
                left_out.append(f"{key.upper()}: parked or retired, so its SITE_LOOK_PAGES are not opened")
        elif url and key.upper() in gone:
            left_out.append(f"{key.upper()}: removed from APEX, so its SITE_LOOK_PAGES are not opened")
        elif url and key:
            wrong.append(f"SITE_LOOK_PAGES: no live project with the key {clean(key.upper(), 10)}")
        else:
            wrong.append(f"SITE_LOOK_PAGES: {clean(key, 10) or 'an entry'} has no address of a page "
                         "on the internet (KEY=https://example.com/page)")
    return list(dict.fromkeys(found)), wrong, left_out


async def no_longer(db, todo: list[Page]) -> list[tuple[str, str]]:
    """(project key, ref) of each open finding here about a page that is not looked at any more: the
    address was corrected, or taken out."""
    from src.findings_ingest.store import OPEN, ref_of
    now = {(page.key.upper(), page.ref(where)) for page in todo for where in (SERVER, PICTURE)}
    rows = (await db.execute(select(Project.key, Recommendation.supporting_signals).join(
        Project, Project.id == Recommendation.project_id).where(
        Project.deleted_at.is_(None), Project.key.is_not(None),
        or_(Recommendation.status.in_(OPEN), Recommendation.status.is_(None)),
        func.array_to_string(Recommendation.supporting_signals, "\n", type_=Text)
        .contains(REF_PREFIX + SOURCE + " ", autoescape=True)))).all()
    refs = [(key, ref_of(signals) or "") for key, signals in rows]
    return [(key, ref) for key, ref in refs
            if ref.startswith((f"{SOURCE} answer <", f"{SOURCE} look <"))
            and (key.upper(), ref) not in now]


async def answer(client: httpx.AsyncClient, url: str) -> Seen:
    """What is wrong with the server's own answer. Every address it sends to is checked before it is
    asked, in words here and once more by the proxy that client goes through (browser.only_out)."""
    try:
        async with asyncio.timeout(ANSWER_SECONDS):
            for _ in range(HOPS):
                if browser.public_page(url, most=4000) is None:
                    raise browser.BrowserError(browser.INSIDE)
                await browser.addresses(httpx.URL(url).raw_host.decode("ascii"))
                async with client.stream("GET", url) as response:
                    status, onward = response.status_code, response.next_request
                if onward is None:
                    break
                url = str(onward.url)
            else:
                return Seen(("sends its visitors round in a circle",), SERVER)
    except httpx.InvalidURL:
        raise browser.BrowserError("that address can't be opened") from None
    except (httpx.HTTPError, OSError, TimeoutError) as e:  # OSError: the name has no address
        logger.info("A page did not answer: %s", type(e).__name__)
        return Seen((NO_ANSWER,), SERVER)
    if status >= 500 or status in GONE:
        return Seen((GONE.get(status) or f"answers with an error ({status})",), SERVER)
    return Seen(walled=status in WALLS)


def draft(page: Page, first: Seen, last: Seen) -> Draft:
    """The finding for a page that two looks found broken in the same place."""
    address, problem = clean(page.url, 120), last.problems[0]
    common = {"source": SOURCE, "project_key": page.key, "ref": page.ref(last.where), "type": "bug-fix",
              # Marked done and still broken a day later: it comes back (store.py)
              "seen_again_at": datetime.now(timezone.utc)}
    if last.where == SERVER:
        before = first.problems[0]
        return Draft(
            **common, severity="high", title=clean(f"{address} {problem}", 200),
            rationale="Oracle opened the page more than once. " + (
                f"Each time it {problem}." if before == problem
                else f"First it {before}, then it {problem}."),
            signals=[f"The page {problem}"], suggested_action=f"Open {page.url} and fix it.",
            expected_benefit="Visitors get the page")
    return Draft(
        **common, severity="medium", title=clean(f"{address} looks broken: {problem}", 200),
        rationale="Oracle took a picture of the page twice, and the vision model on this PC saw "
                  "something broken both times. It can be wrong: open the page to see for yourself.",
        signals=[f"Seen: {seen}" for seen in last.problems],
        suggested_action=f"Open {page.url} and look for: {problem} If the page is right as it is, "
                         "mark this finding rejected and it stays away.",
        expected_benefit="Visitors see a page that works")


def in_turn(todo: list[Page], day: date) -> list[Page]:
    """The day's pages, MOST_PAGES at most, starting one further each day: the last ones aren't
    always the ones left."""
    start = day.toordinal() % len(todo) if todo else 0
    return (todo[start:] + todo[:start])[:MOST_PAGES]


async def look(todo: list[Page], program: str, reader: vision.Reader, client: httpx.AsyncClient,
               take=browser.take, sleep=asyncio.sleep, clock=time.monotonic) -> Looked:
    out = Looked()
    silent: list[tuple[Page, Seen, Seen]] = []
    failed: dict[str, list[str]] = {}  # what went wrong: whose pages
    started = clock()

    async def once(page: Page) -> Seen:
        if page in out.served:
            out.served.remove(page)  # only the last look counts
        said = await answer(client, page.url)
        if said.problems:
            return said
        if not said.walled:
            out.served.append(page)
        problems = await reader.problems(await take(program, page.url))
        return Seen(tuple(problems), PICTURE, said.walled)

    async def judged(page: Page) -> tuple[Seen, Seen]:
        """Two looks that agree on where the problem is, or a last one that found none."""
        first = last = await once(page)
        if last.problems:
            await sleep(AGAIN_SECONDS)
            last = await once(page)
        if last.problems and last.where != first.where:
            # One was the server and one the picture: neither was seen twice yet
            await sleep(AGAIN_SECONDS)
            looks = {first.where: first, last.where: last}
            last = await once(page)
            first = looks[last.where]
        return first, last

    for number, page in enumerate(todo):
        if clock() - started > RUN_SECONDS:
            out.left = len(todo) - number
            break
        try:
            first, last = await judged(page)
        except vision.NoTurn:
            out.left = len(todo) - number
            break
        except (browser.BrowserError, vision.VisionError) as e:
            failed.setdefault(str(e), []).append(page.key)
            continue
        if not last.problems and last.walled:
            # Not fine either: that wall may be all there was to see, so an open finding stays
            out.unsure.append(f"{page.key} {page.url}: the site turns programs away; nothing looks "
                              "broken on what it showed")
        elif not last.problems:
            out.fine.append(page)
        elif last.problems == (NO_ANSWER,):
            silent.append((page, first, last))
        elif last.where == PICTURE and last.walled:
            out.unsure.append(f"{page.key} {page.url}: the site turns programs away, so what is seen "
                              f"may be that ({last.problems[0]})")
        else:
            out.drafts.append(draft(page, first, last))
    out.errors = [f"{', '.join(dict.fromkeys(keys))}: {why}" for why, keys in failed.items()]
    if silent:
        await _silent(out, silent, client)
    return out


async def _silent(out: Looked, silent: list[tuple[Page, Seen, Seen]], client: httpx.AsyncClient) -> None:
    """A page that does not answer is a finding only while the internet works from here, asked now:
    else it is this PC's own connection, not the site."""
    async def now(url: str) -> Seen | None:
        try:
            return await answer(client, url)
        except browser.BrowserError:
            return None  # it leads to an address at home
    there = await now(ELSEWHERE)
    if there is None or there.problems == (NO_ANSWER,):
        out.errors.append(f"{len(silent)} did not answer and GitHub does not either, so this PC may be "
                          "offline")
        return
    # All at once: one after the other could outlast the job, which would then save nothing
    states = await asyncio.gather(*(now(page.url) for page, *_ in silent))
    for (page, _, last), seen in zip(silent, states, strict=True):
        if seen and seen.problems:  # still silent, or an error by now
            out.drafts.append(draft(page, last, seen))
        else:
            out.unsure.append(f"{page.key} {page.url}: did not answer twice, then did")


def make_client(proxy: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=ANSWER_SECONDS, trust_env=False, proxy=proxy,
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
        todo, errors, left_out = await pages(db, settings)
        gone = await no_longer(db, todo)
    if not todo and not errors and not gone:
        return SKIPPED
    today = in_turn(todo, datetime.now(timezone.utc).date())
    async with browser.only_out() as proxy, make_client(proxy) as client:
        found = await look(today, settings.look_browser, vision.make_reader(batch=True), client)
    async with AsyncSessionLocal() as db:
        await save(db, found.drafts, covered=found.covered() + gone,
                   keys_read=[page.key for page in todo], made_by="site-look")
    logger.info("Site look: %d fine, %d broken, %d unsure, %d left for another day; %d Live URLs left "
                "out", len(found.fine), len(found.drafts), len(found.unsure), found.left, len(left_out))
    if errors := errors + found.errors:
        raise SiteLookError("Site look: " + "; ".join(errors))
    return SKIPPED if today and found.left == len(today) else None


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
            if browser.public_page(args.page) is None:
                raise browser.BrowserError("that is not the address of a page on the internet")
            async with browser.only_out() as proxy, make_client(proxy) as client:
                said = await answer(client, args.page)
            if said.problems:
                print(f"The page {said.problems[0]}")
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
        todo, errors, left_out = await pages(db, settings)
    async with browser.only_out() as proxy, make_client(proxy) as client:
        found = await look(todo, settings.look_browser, reader, client)
    for page in found.fine:
        print(f"{page.key} {page.url}: fine")
    for item in found.drafts:
        print(f"{item.project_key} {item.title}\n  " + "\n  ".join(item.signals))
    for words in found.unsure + left_out:
        print(f"Not judged: {words}")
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
