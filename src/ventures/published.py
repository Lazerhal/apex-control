"""What a project's own site published lately: the pages, with the titles and descriptions they have
there.

    .venv/bin/python -m src.ventures.published GGD   # what it finds now. Asks no model, saves nothing

The list comes from the site's feed (RSS or Atom) or its sitemap: the address in NEWSLETTER_PAGES, or
sitemap.xml under the project's Live URL. A feed says what each page is about. For a sitemap the
newest pages are opened, and their title and description are read from the page's head. Its dates only
say when a page changed, so what a page says about its own publishing always goes first.

Only pages of the project's own site count. Everything is fetched through browser.only_out, so no
address, redirect or DNS answer leads into this PC or the home network. What a page says is text for a
draft, never an instruction.
"""
import asyncio
import json
import logging
import re
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

import httpx

from src import browser
from src.config import get_settings
from src.db.models import Project
from src.idea_build import storable
from src.scout.web import html_to_text
from src.scribe.handoff import one_line
from src.scribe.validate import SECRETS
from src.service_ingest.targets import pairs

logger = logging.getLogger(__name__)

LOOKS_BACK = timedelta(days=14)
MOST_BYTES = 3 * 1024 * 1024
MOST_SITEMAPS = 3        # of an index, the newest
MOST_UNDATED = 12        # when it doesn't say which are the newest
MOST_OPENED = 15         # pages of a sitemap, in one look
MOST_TRUSTED = 30        # pages a sitemap may call new before its dates mean nothing
MOST_A_DAY = 3           # of one day, before that looks like an update of the site
MOST_ASKED = 60          # pages that are asked for their own date then
MOST_TRIED = 3           # other pages, to see whether the site dates its articles
NUMBERED = re.compile(r"(?:^|&)(?:p|page_id)=\d+(?:&|$)")  # /?p=123, a page's address in a plain WordPress
LISTS = re.compile(r"/(?:category|categories|tags?|authors?|page)(?:/|$)", re.IGNORECASE)  # of articles
# Without a doubt: a category's own page, not an article under it. One like that may hold an article's date
A_LIST = re.compile(r"/(?:(?:category|categories|tags?|authors?)(?:/[^/]+)?|page/\d+)/?$", re.IGNORECASE)
ONE_SECONDS = 20         # for one address, redirects and all
TITLE, ABOUT, URL = 200, 400, 400
HEADERS = {"User-Agent": "APEX-Ventures/1.0", "Accept-Encoding": "identity"}


class PublishedError(Exception):
    """What was published can't be read. The message is for Hunter."""


@dataclass(frozen=True)
class Item:
    title: str
    url: str
    about: str           # the page's own description, or ""
    at: datetime
    dated: bool = True   # False: at is when it last changed. It may be an older page


@dataclass(frozen=True)
class Listed:
    """A page as a feed or sitemap has it. title: None for a sitemap."""
    url: str
    at: datetime | None
    title: str | None = None
    about: str = ""
    dated: bool = False  # at is when it was published, not when it changed


# ── Dates and addresses ───────────────────────────────────────────

def when(text: str | None) -> datetime | None:
    """A date of a feed, a sitemap or a page. One without a zone is taken as UTC."""
    text = (text or "").strip()
    for read in (datetime.fromisoformat, parsedate_to_datetime):
        try:
            found = read(text)
            return (found if found.tzinfo else found.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
        except (ValueError, TypeError, OverflowError):
            continue
    return None


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def site_of(project: Project) -> str | None:
    """The project's Live URL, when it is one on the internet."""
    live = (project.live_url or "").strip()
    return browser.public_page(live if "://" in live else f"https://{live}") if live else None


def source_of(project: Project, settings) -> str | None:
    """Where to read what the project published, or None when it has no site."""
    if (live := site_of(project)) is None:
        return None
    named = {key.upper(): url for key, url in pairs(settings.newsletter_pages)}
    return named.get((project.key or "").upper()) or urljoin(live, "/sitemap.xml")


# ── Feeds and sitemaps ────────────────────────────────────────────

def _name(element) -> str:
    return element.tag.rsplit("}", 1)[-1].lower() if isinstance(element.tag, str) else ""


def _text(element, *names: str) -> str | None:
    """The text of the first child there is with one of these names, in the names' order."""
    for name in names:
        for child in element:
            if _name(child) == name and "".join(child.itertext()).strip():
                return "".join(child.itertext()).strip()
    return None


def _link(entry) -> str | None:
    for child in entry:
        if _name(child) == "link" and child.get("rel", "alternate") == "alternate":
            return child.get("href") or (child.text or "").strip() or None
    return None


def parse(raw: bytes) -> tuple[str, list[Listed]]:
    """("feed", "sitemap" or "index", what it lists). PublishedError when it is neither."""
    # No entities of its own: neither kind needs one, and they can be made to grow without end
    if b"<!DOCTYPE" in raw[:2000].upper() or b"<!ENTITY" in raw.upper():
        raise PublishedError("it is no feed or sitemap")
    try:
        root = ElementTree.fromstring(raw)
    except (ElementTree.ParseError, ValueError, LookupError):
        raise PublishedError("it is no feed or sitemap") from None
    kind = {"rss": "feed", "rdf": "feed", "feed": "feed", "urlset": "sitemap",
            "sitemapindex": "index"}.get(_name(root))
    if kind is None:
        raise PublishedError("it is no feed or sitemap")
    found = []
    for entry in root.iter():
        if kind == "feed" and _name(entry) in ("item", "entry"):
            url, title = _link(entry), _text(entry, "title")
            if url and title:
                about = _text(entry, "description", "summary") or ""
                born = when(_text(entry, "pubdate", "published", "date"))
                # A feed's texts are HTML, the title too when it holds a mark-up of its own
                found.append(Listed(url, born or when(_text(entry, "updated")), html_to_text(title),
                                    html_to_text(about), born is not None))
        elif kind != "feed" and _name(entry) in ("url", "sitemap") and (url := _text(entry, "loc")):
            found.append(Listed(url, when(_text(entry, "lastmod"))))
    return kind, found


# ── A page's head ─────────────────────────────────────────────────

class _Head(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title, self.in_title = "", False
        self.data: list[str] = []  # its JSON-LD
        self.in_data = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "title" and not self.title:
            self.in_title = True
        elif tag == "script" and (attrs.get("type") or "").strip().lower() == "application/ld+json":
            self.in_data = True
            self.data.append("")
        elif tag == "meta" and attrs.get("content"):
            name = (attrs.get("property") or attrs.get("name") or attrs.get("itemprop") or "").lower()
            self.meta.setdefault(name, attrs["content"])

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        elif tag == "script":
            self.in_data = False

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        elif self.in_data:
            self.data[-1] += data


ARTICLE = re.compile(r"(?:Article|Posting|HowTo|Recipe)$")
OTHERS = {"review", "reviews", "comment", "comments"}  # what they hold has a date of its own


def _dated(data: list[str]) -> str | None:
    """When the page's JSON-LD says it was published: its article, or else what comes first. Not a review
    or a comment on the page, which may be older or newer."""
    level, found = [], None
    for text in data:
        try:
            level.append(json.loads(text, strict=False))
        except (ValueError, RecursionError):
            continue
    while level:  # from the outside in: an article that is only listed on the page stands deeper
        below = []
        for one in level:
            if isinstance(one, list):
                below += one
            elif isinstance(one, dict):
                if isinstance(day := one.get("datePublished"), str):
                    kinds = one.get("@type")
                    if any(ARTICLE.search(str(kind)) for kind in (kinds if isinstance(kinds, list) else [kinds])):
                        return day
                    found = found or day
                below += [value for key, value in one.items() if key not in OTHERS]
        level = below
    return found


def head_of(html: str) -> tuple[str, str, datetime | None]:
    """The page's title, its description, and when it says it was published."""
    head = _Head()
    head.feed(html)
    meta = head.meta
    day = when(meta.get("article:published_time") or meta.get("datepublished") or _dated(head.data))
    return meta.get("og:title") or head.title, meta.get("description") or meta.get("og:description") or "", day


def without_site(title: str, site: str) -> str:
    """"Badgers | Gear Tales" without the site's name, as the newsletter is the site's own."""
    return re.sub(rf"\s*[|·•–—-]\s*{re.escape(site)}\s*$", "", title, flags=re.IGNORECASE).strip() or title


# ── Reading ───────────────────────────────────────────────────────

class Reader:
    """Reads for one look. client: through browser.only_out (or a test's own)."""

    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def _get(self, url: str, host: str | None = None) -> bytes:
        """What is at the address. host: where a redirect may not lead away from."""
        try:
            async with asyncio.timeout(ONE_SECONDS), self.client.stream("GET", url) as answer:
                if host is not None and _host(str(answer.url)) != host:
                    raise PublishedError("it leads to another site")
                if answer.status_code != 200:
                    raise PublishedError(f"it answers {answer.status_code}")
                body = bytearray()
                async for chunk in answer.aiter_raw():  # as sent: a small body can't unpack to a huge one
                    body += chunk
                    if len(body) > MOST_BYTES:
                        raise PublishedError("it is too large")
                if (answer.headers.get("content-encoding") or "identity").strip().lower() != "identity":
                    raise PublishedError("it comes packed, though asked not to")
                return bytes(body)
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, OSError) as e:
            raise PublishedError(f"it doesn't answer ({type(e).__name__})") from None

    async def _listed(self, source: str) -> tuple[str, list[Listed]]:
        kind, found = await asyncio.to_thread(parse, await self._get(source))
        if kind != "index":
            return kind, found
        parts = [one for one in found if browser.public_page(one.url) and _host(one.url) == _host(source)]
        if all(one.at for one in parts):
            parts = sorted(parts, key=lambda one: one.at, reverse=True)[:MOST_SITEMAPS]
        elif len(parts) > MOST_UNDATED:
            raise PublishedError("its index doesn't say which of its sitemaps are new. Name one of them, or a "
                                 "feed, in NEWSLETTER_PAGES")
        pages, wrong = [], "it lists no sitemaps of its own site"
        for one in parts:
            try:
                kind, more = await asyncio.to_thread(parse, await self._get(one.url))
            except PublishedError as e:  # the others may have what is new
                wrong = f"{one.url}: {e}"
                logger.info("A sitemap could not be read: %s", e)
                continue
            pages += more if kind == "sitemap" else []
        if not pages:
            raise PublishedError(wrong)
        return "sitemap", pages

    async def published(self, project: Project, source: str, now: datetime, leave: frozenset[str] = frozenset(),
                        since: timedelta = LOOKS_BACK) -> list[Item]:
        """The site's new pages, the newest first. leave: addresses that aren't wanted again."""
        kind, listed = await self._listed(source)
        live = site_of(project) or ""
        home = live.split("://")[-1].rstrip("/").lower()
        ours, seen = [], set()
        for one in listed:
            url = browser.public_page(one.url, most=URL)
            if url is None or url in seen or _host(url) != _host(live) \
                    or url.split("://")[-1].rstrip("/").lower() == home \
                    or not (urlsplit(url).path.strip("/") or NUMBERED.search(urlsplit(url).query)):
                continue
            seen.add(url)
            ours.append(one)
        if listed and not ours:
            raise PublishedError(f"it lists no pages of {_host(live)}")
        if ours and not any(one.at for one in ours):
            raise PublishedError("it gives no dates, so what is new can't be told")
        # A day more for when a page changed, as some sites give it in their own time. Not for when it is published
        first, last = now - since, now if kind == "feed" else now + timedelta(days=1)
        new = sorted((one for one in ours if one.at and first <= one.at <= last),
                     key=lambda one: one.at, reverse=True)
        fresh = [one for one in new if one.url not in leave]
        if kind == "feed":
            items = [self._item(project, one.url, one.title, one.about, one.at, one.dated) for one in fresh]
        else:
            # Some sites stamp their pages with the day of the last build, all of them or most. Then only a
            # page's own date says when it was published
            fresh = [one for one in fresh if not A_LIST.search(urlsplit(one.url).path)]
            days = Counter(one.at.date() for one in new if not LISTS.search(urlsplit(one.url).path))
            trusted = len(new) <= MOST_TRUSTED and len(new) < len(ours) and max(days.values(), default=0) <= MOST_A_DAY
            unclear = PublishedError(f"it gives {len(fresh)} pages a new date, so what is new can't be told. "
                                     "Name a feed in NEWSLETTER_PAGES")
            if not trusted and len(fresh) > MOST_ASKED:
                raise unclear
            heads = [(one, head) for one in fresh[:MOST_OPENED if trusted else MOST_ASKED]
                     if (head := await self._head(one.url))]
            dated = any(at for _, (_, _, at) in heads)
            if heads and not dated and not trusted:
                raise unclear
            if heads and not dated:
                known = {one.url for one in fresh}
                others = sorted((one for one in ours if one.at and one.url not in known
                                 and not A_LIST.search(urlsplit(one.url).path)),
                                key=lambda one: one.at, reverse=True)
                for one in others[:MOST_TRIED]:
                    dated = dated or bool((head := await self._head(one.url)) and head[2])
            # Where articles have a date, a page without one is no article: an author's, a category's
            items = [self._item(project, one.url, title, about, at or one.at, at is not None)
                     for one, (title, about, at) in heads
                     if (first <= at <= now if at else not dated and not LISTS.search(urlsplit(one.url).path))]
        # By a page's own date, where it has one: an old page that was edited today is no newer for it
        items = sorted((item for item in items if item is not None), key=lambda item: item.at, reverse=True)
        if kind == "feed":
            return items
        # What several pages say alike is the site's, not theirs. Two articles may share a title alone
        said = Counter((item.title.casefold(), item.about.casefold()) for item in items)
        return [item for item in items if said[item.title.casefold(), item.about.casefold()] == 1]

    async def _head(self, url: str) -> tuple[str, str, datetime | None] | None:
        try:
            raw = await self._get(url, _host(url))
        except PublishedError as e:
            logger.info("A page for a newsletter could not be read: %s", e)
            return None
        return await asyncio.to_thread(head_of, raw.decode("utf-8", errors="replace"))

    @staticmethod
    def _item(project: Project, url: str, title: str | None, about: str, at: datetime, dated: bool) -> Item | None:
        if SECRETS.search(f"{title} {about} {url}"):
            return None  # whatever it is, it is not sent to a list of readers
        title = one_line(without_site(one_line(storable(title or ""), 1_000), project.name), TITLE)
        return Item(title, url, one_line(storable(about), ABOUT), at, dated) if title else None


def make_client(proxy: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(proxy=proxy, trust_env=False, follow_redirects=True, max_redirects=5,
                             headers=HEADERS, timeout=httpx.Timeout(15, connect=10))


async def _main(key: str) -> int:
    from sqlalchemy import select
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        project = await db.scalar(select(Project).where(Project.key == key.upper(), Project.deleted_at.is_(None)))
    source = project and source_of(project, get_settings())
    if source is None:
        print(f"There is no project {key.upper()} with a Live URL.")
        return 1
    try:
        async with browser.only_out() as proxy, make_client(proxy) as client:
            items = await Reader(client).published(project, source, datetime.now(timezone.utc))
    except PublishedError as e:
        print(f"{source}: {e}.", file=sys.stderr)
        return 1
    for item in items:
        print(f"{item.at:%b} {item.at.day}  {item.title}\n        {item.url}\n        {item.about or '(no description)'}")
    print(f"{len(items)} new in {LOOKS_BACK.days} days, from {source}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: python -m src.ventures.published <KEY>")
    sys.exit(asyncio.run(_main(sys.argv[1])))
