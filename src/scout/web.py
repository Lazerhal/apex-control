"""Searching with SearXNG and fetching result pages as plain text.

Pages come from anywhere on the web: their text is data for the model, nothing more.
"""
import asyncio
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

MAX_RESULTS = 5
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3
SEARCH_TIMEOUT = httpx.Timeout(15, connect=5)
PAGE_TIMEOUT = httpx.Timeout(10, connect=5)
# The most one page may take in all, redirects included; pages are fetched at the same time
PAGE_DEADLINE_SECONDS = 20
SEARCH_DEADLINE_SECONDS = 20
# Each page is cut to this many characters before it goes to the model
MAX_PAGE_CHARS = 4000
TEXT_TYPES = ("text/html", "application/xhtml+xml", "text/plain")
# identity: the 2 MB cap is on the bytes as sent, so compressed pages are not accepted
HEADERS = {"User-Agent": "APEX-Scout/1.0", "Accept": "text/html, text/plain;q=0.9",
           "Accept-Encoding": "identity"}


class SearchError(Exception):
    """The search gave no results. The message is safe to show and to store."""


@dataclass
class SearchResult:
    url: str
    title: str
    snippet: str
    published: str | None = None  # when the page is from, as the search engine says (YYYY-MM-DD)


@dataclass
class Page:
    url: str
    title: str
    text: str
    fetched: bool  # False: the page could not be read and text is the search snippet


def _web_url(url) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def _day(value) -> str | None:
    """The day of SearXNG's publishedDate ("2026-11-03T00:00:00")."""
    try:
        return date.fromisoformat(value[:10]).isoformat()
    except (TypeError, ValueError):
        return None


async def search(searxng_url: str, question: str, transport=None) -> list[SearchResult]:
    """The top results for the question, each URL once."""
    try:
        async with (asyncio.timeout(SEARCH_DEADLINE_SECONDS),
                    httpx.AsyncClient(transport=transport, timeout=SEARCH_TIMEOUT) as client):
            res = await client.get(f"{searxng_url.rstrip('/')}/search",
                                   params={"q": question, "format": "json"})
    except (httpx.HTTPError, TimeoutError) as e:
        raise SearchError(f"SearXNG could not be reached ({type(e).__name__})") from None
    if res.status_code != 200:
        raise SearchError(f"SearXNG returned {res.status_code}")
    try:
        results = res.json().get("results")
    except (ValueError, AttributeError):
        raise SearchError("SearXNG did not return JSON results") from None
    found, seen = [], set()
    for item in results if isinstance(results, list) else []:
        url = item.get("url") if isinstance(item, dict) else None
        if not _web_url(url) or url in seen:
            continue
        seen.add(url)
        found.append(SearchResult(url=clean(url), title=clean(str(item.get("title") or url))[:300],
                                  snippet=clean(str(item.get("content") or ""))[:1000],
                                  published=_day(item.get("publishedDate"))))
        if len(found) == MAX_RESULTS:
            break
    return found


# ── Pages ─────────────────────────────────────────────────────────

class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template", "iframe", "object", "title"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section",
             "article", "pre", "blockquote", "table", "ul", "ol"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.skipping = [], 0

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.skipping = 0  # whatever was left unclosed before the body
        elif tag in self.SKIP:
            self.skipping += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skipping:
            self.skipping -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skipping:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    return tidy("".join(parser.parts))


def tidy(text: str) -> str:
    lines = (re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in text.splitlines())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


async def _resolve(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


async def public_address(host: str, resolver=_resolve) -> str | None:
    """An address to connect to, if every address the host has is on the public internet;
    otherwise None. Pages on this machine or its network (the API, Ollama, the router) are
    never fetched."""
    try:
        addresses = [host] if _is_ip(host) else await resolver(host)
    except (OSError, UnicodeError):
        return None
    try:
        parsed = [ipaddress.ip_address(a.split("%", 1)[0]) for a in addresses]
    except ValueError:
        return None
    return str(parsed[0]) if parsed and all(ip.is_global for ip in parsed) else None


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def clean(text: str) -> str:
    """Text from outside that the database and JSON can hold: no NULs, no lone surrogates."""
    return text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def _parse(raw: bytes, encoding: str, content_type: str) -> str:
    text = clean(raw.decode(encoding, errors="replace"))
    return tidy(text) if content_type == "text/plain" else html_to_text(text)


async def _read_capped(res: httpx.Response) -> bytes:
    """At most MAX_PAGE_BYTES of the body as sent. Raw bytes, never decompressed: a small
    compressed body could otherwise grow far past the cap before it is cut."""
    body = bytearray()
    async for chunk in res.aiter_raw():
        body.extend(chunk[:MAX_PAGE_BYTES - len(body)])
        if len(body) >= MAX_PAGE_BYTES:
            break  # the rest is never downloaded
    return bytes(body)


def _request_to(target: httpx.URL, address: str) -> dict:
    """Connect to the address that was checked, not whatever a second lookup returns (DNS
    rebinding). The Host header and TLS name stay the page's own."""
    return {"url": target.copy_with(host=address),
            "headers": {**HEADERS, "Host": target.netloc.decode("ascii")},
            "extensions": {"sni_hostname": target.host} if target.scheme == "https" else {},
            "follow_redirects": False}


async def fetch_text(client: httpx.AsyncClient, url: str, resolver=_resolve,
                     allowed: Callable[[str], Awaitable[bool]] | None = None) -> str | None:
    """The page's text, or None if it is not a public text page that could be read. allowed is
    asked about each address before it is, redirects too (robots.txt: src/scout/scan_web.py)."""
    for _ in range(MAX_REDIRECTS + 1):
        if not _web_url(url):
            return None
        target = httpx.URL(url)
        if allowed is not None and not await allowed(url):
            return None
        address = await public_address(target.host, resolver)
        if address is None:
            return None
        async with client.stream("GET", **_request_to(target, address)) as res:
            if res.is_redirect and res.headers.get("location"):
                url = urljoin(url, res.headers["location"])
                continue  # the next address is checked like the first
            if res.status_code != 200:
                return None
            content_type = res.headers.get("content-type", "").split(";")[0].strip().lower()
            if content_type not in TEXT_TYPES:
                return None
            # Compressed anyway, despite Accept-Encoding: identity: not read (the snippet is used)
            if (res.headers.get("content-encoding", "").strip().lower() or "identity") != "identity":
                return None
            raw = await _read_capped(res)
            encoding = res.charset_encoding or "utf-8"
        # Parsing 2 MB takes a while: off the event loop, so the API keeps answering
        return await asyncio.to_thread(_parse, raw, encoding, content_type)
    return None


async def fetch_robots(client: httpx.AsyncClient, url: str, resolver=_resolve) -> str | None:
    """What the robots.txt of this URL's site says: "" when it has none, and None when that can't be
    known (no answer, a server error, a refusal), so that nothing there may be read."""
    url = urljoin(url, "/robots.txt")
    for _ in range(MAX_REDIRECTS + 1):
        if not _web_url(url):
            return None
        target = httpx.URL(url)
        address = await public_address(target.host, resolver)
        if address is None:
            return None
        async with client.stream("GET", **_request_to(target, address)) as res:
            if res.is_redirect and res.headers.get("location"):
                url = urljoin(url, res.headers["location"])
                continue
            if res.status_code != 200:
                # 404 and the like: the site has no rules. A site that refuses even those (401,
                # 403) or is overrun (429) is left alone, which is stricter than RFC 9309 asks
                return "" if 400 <= res.status_code < 500 and res.status_code not in (401, 403, 429) else None
            if (res.headers.get("content-encoding", "").strip().lower() or "identity") != "identity":
                return None
            return (await _read_capped(res)).decode("utf-8", errors="replace")
    return None


async def fetch_pages(results: list[SearchResult], transport=None,
                      resolver=_resolve) -> list[Page]:
    """Every result as a page, all fetched at once. A page that cannot be read keeps its
    search snippet; one with neither text nor snippet is left out."""
    async with httpx.AsyncClient(transport=transport, timeout=PAGE_TIMEOUT) as client:
        async def one(result: SearchResult) -> Page | None:
            try:
                # A page sent a byte at a time would never hit httpx's per-read timeout
                async with asyncio.timeout(PAGE_DEADLINE_SECONDS):
                    text = await fetch_text(client, result.url, resolver)
            except Exception:  # one bad page (network, encoding, odd HTML) must not stop the rest
                text = None
            if text:
                return Page(result.url, result.title, text[:MAX_PAGE_CHARS], fetched=True)
            if result.snippet.strip():
                return Page(result.url, result.title, result.snippet.strip(), fetched=False)
            return None
        pages = await asyncio.gather(*(one(r) for r in results))
    return [p for p in pages if p is not None]
