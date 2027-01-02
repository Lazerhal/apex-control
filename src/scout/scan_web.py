"""How a scan reads pages: few, one after the other, and only what each site's robots.txt allows.

A question Hunter asks reads five pages once (src/scout/web.py). A scan runs by itself and reads
more, so it asks each site first, waits between two reads of one site, and stops at MOST_PAGES.
"""
import asyncio
import logging
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from src.scout import robots
from src.scout.web import (
    PAGE_DEADLINE_SECONDS, PAGE_TIMEOUT, SearchResult, _resolve, fetch_robots, fetch_text,
)

logger = logging.getLogger(__name__)

MOST_PAGES = 30         # in one scan, robots.txt files apart
PAUSE_SECONDS = 2       # between two requests to one site, unless it asks for more
MOST_DELAY = 30         # a site that asks for more than this is left alone
# A page is longer than this only when it is no page to read: what is past it is not looked at
MOST_CHARS = 200_000


@dataclass(frozen=True)
class Read:
    """One page. url: where its text was found, so the last address when the first one leads elsewhere.
    whole: its text was read; else text is what the search engine shows of it."""
    url: str
    title: str
    text: str
    whole: bool
    published: str | None = None


def site(url: str) -> str:
    """The URL's scheme and host, as robots.txt counts a site."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower()


def same_page(one: str, other: str) -> bool:
    """Whether two addresses differ only in http or https, www. or a slash at the end. A port is another
    place, apart from the scheme's own."""
    def plain(url: str):
        parts = urlsplit(url)
        return (parts.hostname or "").lower().removeprefix("www."), \
            None if parts.port == {"http": 80, "https": 443}.get(parts.scheme) else parts.port, parts.path.rstrip("/"), parts.query
    return plain(one) == plain(other)


class Reader:
    """Reads for one scan. sleep and clock are for tests."""

    def __init__(self, client: httpx.AsyncClient, resolver=_resolve, sleep=asyncio.sleep,
                 clock=time.monotonic):
        self.client, self.resolver, self.sleep, self.clock = client, resolver, sleep, clock
        self.rules: dict[str, robots.Rules] = {}
        self.asked: dict[str, float] = {}   # when each site was last asked for anything
        self.seen: dict[str, Read] = {}     # by address, so that no page is read twice
        self.read_whole = 0
        self.tried: set[str] = set()        # pages it asked for. Others it had no room for
        self.forbidden: set[str] = set()    # pages robots.txt keeps Scout from

    async def _wait(self, of: str, seconds: float) -> None:
        if of in self.asked:
            left = self.asked[of] + seconds - self.clock()
            if left > 0:
                await self.sleep(left)
        self.asked[of] = self.clock()

    async def _allowed(self, url: str) -> bool:
        """Whether the site lets Scout read this page, after the wait it asks for."""
        of = site(url)
        if of not in self.rules:
            await self._wait(of, PAUSE_SECONDS)
            try:
                async with asyncio.timeout(PAGE_DEADLINE_SECONDS):
                    text = await fetch_robots(self.client, url, self.resolver)
            except Exception as e:  # no answer: nothing is known, so nothing is read
                logger.info("A robots.txt could not be read: %s", type(e).__name__)
                text = None
            self.rules[of] = robots.NOTHING if text is None else await asyncio.to_thread(robots.parse, text)
        rules = self.rules[of]
        if rules.delay > MOST_DELAY or not rules.allow(url):
            self.forbidden.add(url)
            return False
        await self._wait(of, max(PAUSE_SECONDS, rules.delay))
        return True

    async def read(self, result: SearchResult) -> Read | None:
        """The page, or what the search engine shows of it; None when there is neither."""
        if result.url in self.seen:
            return self.seen[result.url]
        text, last = None, result.url

        async def allowed(url: str) -> bool:
            nonlocal last
            last = url
            return await self._allowed(url)
        if len(self.tried) < MOST_PAGES and result.url not in self.tried:
            self.tried.add(result.url)
            try:
                # The waits come on top of the page's own time: PAGE_TIMEOUT bounds each answer
                async with asyncio.timeout(PAGE_DEADLINE_SECONDS + 4 * MOST_DELAY):
                    text = await fetch_text(self.client, result.url, self.resolver, allowed)
            except Exception as e:  # one bad page must not stop the scan
                logger.info("A page could not be read: %s", type(e).__name__)
        if text:
            self.read_whole += 1
            page = Read(result.url, result.title, text[:MOST_CHARS], True, result.published)
            if not same_page(last, result.url):
                # It led elsewhere. What the search engine said of the first address isn't said of this one
                there = self.seen.get(last)
                page = self.seen[last] = there if there and there.whole else Read(last, "", page.text, True)
        elif result.snippet.strip():
            page = Read(result.url, result.title, f"{result.title}\n{result.snippet.strip()}", False,
                        result.published)
        else:
            return None
        self.seen[result.url] = page
        return page


def client(transport=None) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=transport, timeout=PAGE_TIMEOUT)
