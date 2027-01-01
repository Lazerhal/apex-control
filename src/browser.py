"""Pictures of web pages, taken by a Chrome on this PC with no window and no profile.

LOOK_BROWSER names the program (README: Oracle looks at the live pages). Empty: nothing is taken, and
what needs a picture is off. Each picture gets a new, empty profile that is deleted after it, so the page
sees no login, cookie or history of anyone, and leaves none. Chrome's own sandbox stays on.

All it loads goes through a proxy (only_out) that leads nowhere but to the internet.
"""
import asyncio
import ipaddress
import logging
import shutil
import socket
import tempfile
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from urllib.parse import urlsplit

from src.forge_worker.runner import run_command

logger = logging.getLogger(__name__)

WIDTH, HEIGHT = 1280, 1600  # a laptop's width, and about two screens down
SETTLE_SECONDS = 10         # how long the page gets to load and draw, in Chrome's own clock
TIMEOUT_SECONDS = 60        # for all of it
MAX_URL = 500

CONNECT_SECONDS = 10        # for one address of a server
MAX_HEAD = 64 * 1024        # of a request, before its body
INSIDE = "the page is at, or leads to, an address that is not on the internet"
PNG_END = b"\0\0\0\0IEND\xaeB`\x82"  # what every whole PNG ends with


class BrowserError(Exception):
    """No picture was taken. The message is safe to show: never what Chrome or the page said."""


def public_page(url: str | None, most: int = MAX_URL) -> str | None:
    """The address if it is one of a page on the internet, else None: never this PC, the home
    network, a file, or an address with a login in it."""
    url = (url or "").strip()
    # A browser reads a backslash as a slash, so it could see another host than urlsplit does
    if not url or len(url) > most or not url.isprintable() or any(c.isspace() or c in '<>"\\' for c in url):
        return None
    try:
        parts = urlsplit(url)
        host, _ = parts.hostname or "", parts.port  # an odd port raises
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or parts.username is not None or parts.password is not None:
        return None
    try:
        return url if ipaddress.ip_address(host).is_global else None
    except ValueError:
        pass
    name = host.rstrip(".")
    if "." not in name or name.endswith((".local", ".internal", ".localhost", ".lan", ".home", ".arpa")):
        return None
    # 127.1 and 0x7f.0.0.1 are names to ipaddress and addresses to a browser
    return None if name.rsplit(".", 1)[1][:1].isdigit() else url


# ── The way out ───────────────────────────────────────────────────

async def addresses(host: str) -> list[str]:
    """The addresses of a server on the internet. BrowserError when one of them is this PC's or the
    home network's, whatever the name says, or when none is IPv4; OSError when there are none. Only
    IPv4: with IPv6, what is at home can have an address of the internet's too, and nothing here would
    tell it apart."""
    try:
        found = [str(ipaddress.ip_address(host))]
    except ValueError:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
        found = list(dict.fromkeys(info[4][0] for info in infos))
    for one in found:
        address = ipaddress.ip_address(one.split("%", 1)[0])
        if not (getattr(address, "ipv4_mapped", None) or address).is_global:
            raise BrowserError(INSIDE)
    if not (found := [one for one in found if ":" not in one]):
        raise BrowserError("that address has no IPv4, the only kind opened here")
    return found


async def _connect(host: str, port: int):
    """A connection to an address that was checked, never to what a second lookup says."""
    problem = OSError("no address")
    for address in await addresses(host):
        try:
            async with asyncio.timeout(CONNECT_SECONDS):
                return await asyncio.open_connection(address, port)
        except (OSError, TimeoutError) as e:
            problem = e
    raise problem


async def _copy(source: asyncio.StreamReader, to: asyncio.StreamWriter) -> None:
    while data := await source.read(65536):
        to.write(data)
        await to.drain()


async def _pass_on(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """One connection of the browser's. Where it may not go or nobody answers, it is closed."""
    async with asyncio.timeout(CONNECT_SECONDS):
        head = await reader.readuntil(b"\r\n\r\n")
    first, *lines = head.decode("latin-1").split("\r\n")
    method, target, version = first.split(" ")
    tunnel = method == "CONNECT"  # for https: what goes through it can't be read here
    to = urlsplit(f"//{target}" if tunnel else target)
    if not to.hostname or not tunnel and to.scheme != "http":
        return
    out_reader, out = await _connect(to.hostname, to.port or (443 if tunnel else 80))
    try:
        if tunnel:
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        else:
            # One request a connection: the next one may be for another server
            kept = [line for line in lines
                    if line.split(":", 1)[0].lower() not in ("connection", "proxy-connection", "keep-alive")]
            path = (to.path or "/") + (f"?{to.query}" if to.query else "")
            out.write("\r\n".join([f"{method} {path} {version}", "Connection: close", *kept])
                      .encode("latin-1"))
        ways = [asyncio.create_task(_copy(reader, out)), asyncio.create_task(_copy(out_reader, writer))]
        try:
            await asyncio.wait(ways, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for way in ways:
                way.cancel()
            await asyncio.gather(*ways, return_exceptions=True)
    finally:
        out.close()


@asynccontextmanager
async def only_out():
    """The address of a proxy that leads only to the internet, for as long as this lasts. It looks each
    name up itself and connects to the address it checked, so no page, redirect, script or DNS answer
    leads into this PC or the home network."""
    open_now: set[asyncio.Task] = set()

    async def serve(reader, writer):
        open_now.add(task := asyncio.current_task())
        try:
            with suppress(OSError, TimeoutError, ValueError, BrowserError, asyncio.IncompleteReadError,
                          asyncio.LimitOverrunError):
                await _pass_on(reader, writer)
        except asyncio.CancelledError:
            pass  # the end of only_out
        finally:
            open_now.discard(task)
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, limit=MAX_HEAD)
    try:
        yield "http://127.0.0.1:%d" % server.sockets[0].getsockname()[1]
    finally:
        server.close()
        for task in (left := list(open_now)):
            task.cancel()
        await asyncio.gather(*left, return_exceptions=True)


# ── The browser ───────────────────────────────────────────────────

def find(program: str) -> str | None:
    """The browser's path, or None when it isn't there."""
    return shutil.which(str(Path(program).expanduser())) if program.strip() else None


def command(program: str, url: str, picture: Path, profile: Path, proxy: str | None) -> list[str]:
    """proxy: the only way out it has. None: it runs in a sandbox with no network
    (src/forge_worker/pages.py), where the page is on this machine and Chrome can't set up a sandbox
    of its own."""
    if proxy is None:  # /dev/shm may be small or missing there
        limits = ["--no-sandbox", "--disable-dev-shm-usage"]
    else:
        limits = [
            # Without the second one, Chrome goes to localhost past the proxy
            f"--proxy-server={proxy}", "--proxy-bypass-list=<-loopback>", "--disable-quic",
            # WebRTC sends UDP past a proxy too. Which of the two counts depends on the Chrome
            "--webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]
    return [program, "--headless=new", f"--screenshot={picture}", f"--user-data-dir={profile}",
            f"--window-size={WIDTH},{HEIGHT}", f"--virtual-time-budget={SETTLE_SECONDS * 1000}",
            "--hide-scrollbars", "--mute-audio", "--no-first-run", "--no-default-browser-check",
            "--disable-extensions", "--disable-sync", "--disable-background-networking",
            *limits,
            "--disable-gpu",  # the card is for the models
            url]


async def take(program: str, url: str) -> bytes:
    """A PNG of the page as somebody who never was there sees it."""
    page, found = public_page(url), find(program)
    if page is None:
        raise BrowserError("that is not the address of a page on the internet")
    if found is None:
        raise BrowserError("LOOK_BROWSER names no program on this PC")
    # ignore_cleanup_errors: a helper of Chrome's may write a last file while it is deleted
    with tempfile.TemporaryDirectory(prefix="apex-look-", ignore_cleanup_errors=True) as folder:
        picture = Path(folder) / "page.png"
        async with only_out() as proxy:
            result = await run_command(command(found, page, picture, Path(folder) / "profile", proxy),
                                       folder, TIMEOUT_SECONDS)
        data = picture.read_bytes() if picture.is_file() else b""
        if not data.endswith(PNG_END):  # none, or cut off when the browser was stopped
            logger.warning("The browser took no picture (exit code %s)", result.code)
            raise BrowserError("the browser took no picture"
                               + (f" in {TIMEOUT_SECONDS} seconds" if result.code == -1 else ""))
        return data
