"""Pictures of web pages, taken by a Chrome on this PC with no window and no profile.

LOOK_BROWSER names the program (README: Oracle looks at the live pages). Empty: nothing is taken, and
what needs a picture is off. Each picture gets a new, empty profile that is deleted after it, so the page
sees no login, cookie or history of anyone, and leaves none. Chrome's own sandbox stays on.
"""
import ipaddress
import logging
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from src.forge_worker.runner import run_command

logger = logging.getLogger(__name__)

WIDTH, HEIGHT = 1280, 1600  # a laptop's width, and about two screens down
SETTLE_SECONDS = 10         # how long the page gets to load and draw, in Chrome's own clock
TIMEOUT_SECONDS = 60        # for all of it
MAX_URL = 500

# Names and addresses of this PC and the home network. Chrome finds none of them, so a page it opens
# can't send it there. (A public name that points into the home network is not covered.)
NOT_OUT = ["localhost", "*.localhost", "*.local", "*.internal", "*.lan", "*.home", "*.arpa", "[*",
           "0.*", "10.*", "127.*", "169.254.*", "192.168.*", *(f"172.{n}.*" for n in range(16, 32)),
           *(f"100.{n}.*" for n in range(64, 128))]


class BrowserError(Exception):
    """No picture was taken. The message is safe to show: never what Chrome or the page said."""


def public_page(url: str | None, most: int = MAX_URL) -> str | None:
    """The address if it is one of a page on the internet, else None: never this PC, the home
    network, a file, or an address with a login in it."""
    url = (url or "").strip()
    if not url or len(url) > most or not url.isprintable() or any(c.isspace() for c in url):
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


def find(program: str) -> str | None:
    """The browser's path, or None when it isn't there."""
    return shutil.which(str(Path(program).expanduser())) if program.strip() else None


def command(program: str, url: str, picture: Path, profile: Path, boxed: bool = False) -> list[str]:
    """boxed: in a sandbox with no network (src/forge_worker/pages.py), where the page is on this
    machine and Chrome can't set up a sandbox of its own."""
    limits = ["--no-sandbox"] if boxed else [
        "--host-resolver-rules=" + ", ".join(f"MAP {name} ~NOTFOUND" for name in NOT_OUT)]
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
        result = await run_command(command(found, page, picture, Path(folder) / "profile"),
                                   folder, TIMEOUT_SECONDS)
        if not picture.is_file():
            logger.warning("The browser took no picture (exit code %s)", result.code)
            raise BrowserError("the browser took no picture"
                               + (f" in {TIMEOUT_SECONDS} seconds" if result.code == -1 else ""))
        return picture.read_bytes()
