"""Pictures of the pages a Forge PR changes.

After the worker opened a PR, it opens the changed pages of the site as they are in that commit and
keeps a picture of each. The API's forge-look job (src/forge_look.py) has the vision model on this PC
read them and says on the PR what looks broken.

Nobody has reviewed the code of that PR yet, so the site is built and run in a bubblewrap sandbox:
the system's programs, a copy of the site's folder, its node_modules (read-only) and nothing else. No
network, no home folder, no other repo, no settings of APEX's and no API: its data is made up
(look_inside.py). The sandbox can only leave files in one new folder, and those are taken as untrusted.

Which pages, and how to run the site, is in the repo's forge-pages.json, read from the branch the PR
goes into: a PR can't change what is run here. A repo without that file has no pictures taken.

By hand, on any checkout with its node_modules installed (keeps the pictures, changes nothing else):

    python -m src.forge_worker.pages ~/repos/apex-control --keep /tmp/pages --page /dashboard/costs
"""
import argparse
import asyncio
import json
import logging
import os
import posixpath
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from src import browser
from src.forge_worker.lite import find_program
from src.forge_worker.runner import cut_text, run_command, scrub

logger = logging.getLogger(__name__)

SITE_FILE = "forge-pages.json"
PICTURES_DIR = ".pictures"  # under the worker's worktree_root
LOOK_FILE = "look.json"
INSIDE = Path(__file__).with_name("look_inside.py")
FRONT_PORT = 3999
MOST_PAGES = 4               # each takes the vision model up to a few minutes
BUILD_SECONDS = 300
START_SECONDS = 60
PICTURE_SECONDS = 60
MAX_DISK_BYTES = 4 * 1024 ** 3  # how much less may be free while the site is built and opened
MIN_FREE_MEMORY = 1024 ** 3  # with less than this left on the PC, the sandbox is stopped
GIT_SECONDS = 60
MAX_PICTURE_BYTES = 20 * 1024 * 1024
MAX_RESULT_BYTES = 64 * 1024
MAX_PROBLEM = 1500
MAX_SOURCE_BYTES = 1024 * 1024
# What a file of the site brings in: from "./x", import("@/lib/x"), @import "./x.css". @/ is its folder
IMPORTS = re.compile(r"""(?:\bfrom|\bimport|\brequire)\s*\(?\s*["']((?:@|\.{1,2})/[^"']+)["']""")
SOURCES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".css")
# Nothing PR code can choose runs on this PC itself: git calls no other program (a .gitattributes can
# name a filter, and Git LFS a server) and has no GitHub login
GIT_LIMITS = ("-c", "core.hooksPath=/dev/null", "-c", "core.sshCommand=false", "-c", "filter.lfs.smudge=",
              "-c", "filter.lfs.process=", "-c", "filter.lfs.clean=", "-c", "filter.lfs.required=false")
NO_LOGIN = Path("/dev/null/no-gh-login")
# A change to these needs other packages than the ones installed for the base branch
PACKAGES = ("package.json", "package-lock.json")


class PagesError(Exception):
    """No pictures. The message is safe to show and to log."""


@dataclass
class Site:
    folder: str
    build: list[str]
    serve: list[str]
    port: int
    answers: str
    api: str
    storage: dict[str, str]
    pages: dict[str, list[str]]
    ignore: list[str] = field(default_factory=list)

    @property
    def under(self) -> str:
        """What its files' paths start with: nothing when it is in the repo's top folder."""
        folder = posixpath.normpath(self.folder)
        return "" if folder == "." else folder + "/"


def read_site(text: str) -> Site:
    """forge-pages.json, checked: a wrong one says what is wrong instead of half working."""
    def inside(path) -> bool:
        return isinstance(path, str) and bool(path) and not PurePosixPath(path).is_absolute() \
            and ".." not in PurePosixPath(path).parts

    def texts(value) -> bool:
        return isinstance(value, list) and all(isinstance(item, str) and item for item in value)
    try:
        found = json.loads(text)
        site = Site(**{name: value for name, value in found.items() if name != "about"})
    except (ValueError, TypeError, AttributeError):
        raise PagesError(f"{SITE_FILE} is not in the form it needs") from None
    for name, right in (
            ("folder", inside(site.folder)), ("answers", inside(site.answers)),
            ("build", texts(site.build)), ("serve", texts(site.serve) and bool(site.serve)),
            ("port", type(site.port) is int and 1024 <= site.port < 65536 and site.port != FRONT_PORT),
            ("api", isinstance(site.api, str) and site.api.startswith("/") and len(site.api) > 1),
            ("ignore", texts(site.ignore)),
            ("storage", isinstance(site.storage, dict) and texts(list(site.storage.values()))),
            ("pages", isinstance(site.pages, dict) and bool(site.pages) and all(
                page.startswith("/") and texts(files) and files for page, files in site.pages.items()))):
        if not right:
            raise PagesError(f"{SITE_FILE}: {name} is not in the form it needs")
    return site


def used_by(checkout: Path, site: Site, names: set[str]) -> dict[str, set[str]]:
    """Which files each page is made of, its own and all they import: {page: names from folder}. names:
    the site's files. Only reads them, and never through a link."""
    top, imports = checkout / site.folder, {}

    def brought_in(name: str) -> set[str]:
        if name not in imports:
            text = (read_out(top / name, MAX_SOURCE_BYTES) or b"").decode(errors="replace") \
                if name.endswith(SOURCES) else ""
            found = set()
            for path in IMPORTS.findall(text):
                path = path[2:] if path.startswith("@/") else posixpath.join(posixpath.dirname(name), path)
                path = posixpath.normpath(path)
                found |= {path + end for end in ("", *SOURCES, *(f"/index{e}" for e in SOURCES))} & names
            imports[name] = found
        return imports[name]
    result = {}
    for page, own in site.pages.items():
        todo, seen = [name for name in names if name.startswith(tuple(own))], set()
        while todo:
            name = todo.pop()
            if name not in seen:
                seen.add(name)
                todo += brought_in(name)
        result[page] = seen
    return result


def pages_for(site: Site, changed: list[str], used: dict[str, set[str]]) -> tuple[list[str], list[str]]:
    """The pages to picture for these changed files (paths from the repo's top), and the changed ones
    past MOST_PAGES. used: used_by(). A page whose own files are gone was taken out: not pictured."""
    names = [name[len(site.under):] for name in changed if name.startswith(site.under)]
    names = [name for name in names if name != site.answers and not name.startswith(tuple(site.ignore))]
    there = [page for page in site.pages if used[page]]
    found = set()
    for name in names:
        # By its place too: a file that was deleted is in no list, and its page may still need it
        of = [page for page in there if name in used[page] or name.startswith(tuple(site.pages[page]))]
        if 0 < len(of) <= MOST_PAGES:
            found.update(of)
        elif of or not name.startswith(tuple(own for owns in site.pages.values() for own in owns)):
            found.update(there[:1])  # something they may all use: one page shows it
    wanted = [page for page in there if page in found]
    return wanted[:MOST_PAGES], wanted[MOST_PAGES:]


def sandbox(bwrap: str, site: Site, copy: Path, modules: Path, node: str, chrome: str, job: Path,
            out: Path) -> list[str]:
    """The command that runs look_inside.py with no network and only the site in sight."""
    work = f"/work/{site.folder}"
    args = [bwrap, "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--clearenv",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--ro-bind-try", "/etc/fonts", "/etc/fonts",
            "--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--dir", "/tmp/home"]
    paths = ["/usr/bin", "/bin"]
    for program in (node, chrome):
        # Its own folder, where it isn't one of the system's: node under nvm, Chrome in /opt
        beside = Path(program).parent
        if any(home.is_relative_to(beside) for home in (Path.home(), Path.home().resolve())):  # that would show it the home folder, or all of the PC
            raise PagesError(f"{program} is not in a folder of its own")
        if not beside.is_relative_to("/usr"):
            args += ["--ro-bind", str(beside), str(beside)]
    paths.insert(0, str(Path(node).parent))
    return [*args, "--bind", str(copy), "/work", "--ro-bind", str(modules), f"{work}/node_modules",
            "--ro-bind", str(INSIDE), "/look_inside.py", "--ro-bind", str(job), "/job.json",
            "--bind", str(out), "/out", "--chdir", work,
            "--setenv", "PATH", ":".join(paths), "--setenv", "HOME", "/tmp/home",
            "--setenv", "LANG", "C.UTF-8", "--setenv", "CI", "1",
            "--setenv", "NEXT_TELEMETRY_DISABLED", "1",
            # Its real file: the name can lead through /etc/alternatives, which is not in there
            os.path.realpath("/usr/bin/python3"), "/look_inside.py", "/job.json", "/out"]


def job_for(site: Site, pages: list[str], chrome: str) -> dict:
    return {"build": site.build, "serve": site.serve, "port": site.port, "front_port": FRONT_PORT,
            "answers": site.answers, "api": site.api, "storage": site.storage,
            "build_seconds": BUILD_SECONDS, "start_seconds": START_SECONDS,
            "picture_seconds": PICTURE_SECONDS,
            "pages": [{"path": page, "chrome": browser.command(
                chrome, f"http://127.0.0.1:{FRONT_PORT}{page}", Path(f"/out/{number}.png"),
                Path(f"/tmp/profile-{number}"), proxy=None)} for number, page in enumerate(pages)]}


def read_out(path: Path, most: int) -> bytes | None:
    """A file the sandbox left, or None. It may be anything there: a link to a file of this PC's, a
    pipe that never ends, or far too large."""
    try:
        file = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    if not stat.S_ISREG(os.fstat(file).st_mode):
        os.close(file)
        return None
    with os.fdopen(file, "rb") as opened:
        data = opened.read(most + 1)
    return data if len(data) <= most else None


@dataclass
class Taken:
    problem: str | None = None
    # (page, its picture or None, what it asked for that has no made-up answer)
    pages: list[tuple[str, bytes | None, list[str]]] = field(default_factory=list)
    left_out: list[str] = field(default_factory=list)  # changed too, and more than are pictured


def read_result(out: Path, pages: list[str]) -> Taken:
    try:
        found = json.loads(read_out(out / "result.json", MAX_RESULT_BYTES) or b"")
        problem, listed = found["problem"], found["pages"]
        if problem is not None:
            return Taken(problem=cut_text(scrub(plain(problem)), MAX_PROBLEM, keep_end=True))
        missing = [[clean(name) for name in page["missing"][:10]] for page in listed]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise PagesError("the sandbox ended without saying what it saw") from None
    if len(missing) != len(pages):
        raise PagesError("the sandbox ended without saying what it saw")
    taken = [read_out(out / f"{number}.png", MAX_PICTURE_BYTES) for number in range(len(pages))]
    # One cut off when Chrome was stopped is none
    return Taken(pages=[(page, picture if picture and picture.endswith(browser.PNG_END) else None, names)
                        for page, picture, names in zip(pages, taken, missing, strict=True)])


def plain(text) -> str:
    """Without colors, control characters and halves of characters that can't be written down."""
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", str(text))
    return "".join(c for c in text if c.isprintable() or c == "\n")


def clean(text) -> str:
    return "".join(c for c in str(text) if c.isprintable() and c != "`")[:200]


async def _git(git: str, checkout: Path, *args: str) -> str:
    result = await run_command([git, *GIT_LIMITS, *args], str(checkout), GIT_SECONDS, gh_config=NO_LOGIN)
    if not result.ok:
        raise PagesError(f"git {args[0]} failed (exit {result.code})")
    return result.out


async def site_of(git: str, checkout: Path, base: str) -> Site | None:
    """The repo's forge-pages.json as it is in base, or None when it has none."""
    listed = await _git(git, checkout, "ls-tree", "--name-only", base, "--", SITE_FILE)
    return read_site(await _git(git, checkout, "show", f"{base}:{SITE_FILE}")) if listed.strip() else None


async def choose(git: str, checkout: Path, site: Site, changed: list[str]) -> tuple[list[str], list[str]]:
    """pages_for() with the site's files as they are in the checkout's last commit."""
    listed = await _git(git, checkout, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", site.under or ".")
    names = {name[len(site.under):] for name in listed.split("\0") if name}
    return pages_for(site, changed, used_by(checkout, site, names))


def free_memory() -> int | None:
    """What programs could still take, in bytes."""
    try:
        return int(re.search(r"^MemAvailable:\s+(\d+) kB$", Path("/proc/meminfo").read_text(), re.M)[1]) * 1024
    except (OSError, TypeError):
        return None


async def while_it_fits(folder: Path, running):
    """What running gives, unless the PC gets short of room meanwhile. The sandbox's own limits are per
    file and per program (look_inside.py), and it could make any number of both. No limit on the memory
    of each: Chrome and node reserve far more than they use, and would not start."""
    before, task = shutil.disk_usage(folder).free, asyncio.ensure_future(running)
    try:
        while not (await asyncio.wait({task}, timeout=1))[0]:
            if before - shutil.disk_usage(folder).free > MAX_DISK_BYTES:
                raise PagesError(f"the disk lost more than {MAX_DISK_BYTES // 1024 ** 3} GB meanwhile")
            if (left := free_memory()) is not None and left < MIN_FREE_MEMORY:
                raise PagesError("the PC ran short of memory meanwhile")
        return task.result()
    finally:
        task.cancel()  # nothing when it is done; else the sandbox is stopped
        await asyncio.gather(task, return_exceptions=True)


async def take(checkout: Path, site: Site, pages: list[str], *, look_browser: str, git: str = "git",
               bwrap: str = "bwrap", npm: str = "npm") -> Taken:
    """Pictures of these pages as they are in the checkout's last commit."""
    modules = checkout / site.folder / "node_modules"
    if not modules.is_dir() or modules.is_symlink():
        raise PagesError(f"{site.folder} has no node_modules")
    # npm's launcher starts the node next to it, wherever the service's PATH leads
    beside = shutil.which("node", path=str(Path(npm).parent)) if os.path.isabs(npm) else None
    node, chrome, boxed = find_program(beside or "node"), find_program(look_browser), find_program(bwrap)
    for name, found in (("node", node), ("the browser FORGE_LOOK_BROWSER names", chrome), ("bubblewrap", boxed)):
        if found is None:
            raise PagesError(f"{name} is not installed")
    with tempfile.TemporaryDirectory(prefix="forge-pages-", ignore_cleanup_errors=True) as folder:
        top = Path(folder)
        copy, out, job, packed = top / "site", top / "out", top / "job.json", top / "site.tar"
        copy.mkdir()
        out.mkdir()
        # The commit, not the folder: nothing uncommitted, and the checkout is never written to
        await _git(git, checkout, "archive", "--format=tar", "-o", str(packed), "HEAD", "--", site.folder)
        try:
            with tarfile.open(packed) as tar:
                tar.extractall(copy, filter="data")
        except (tarfile.TarError, OSError) as e:
            raise PagesError(f"could not copy the site ({type(e).__name__})") from None
        if (copy / site.folder / "node_modules").exists():
            raise PagesError("the site has its node_modules in git")
        (copy / site.folder / "node_modules").mkdir()
        job.write_text(json.dumps(job_for(site, pages, chrome)))
        limit = BUILD_SECONDS + START_SECONDS + PICTURE_SECONDS * len(pages) + 30
        result = await while_it_fits(top, run_command(
            sandbox(boxed, site, copy, modules, node, chrome, job, out), str(top), limit))
        if not result.ok:
            logger.warning("The sandbox for the pages failed (exit %s): %s", result.code,
                           result.message()[-300:])
            raise PagesError("the sandbox failed" if result.code != -1 else f"took more than {limit} seconds")
        return read_result(out, pages)


def keep(taken: Taken, folder: Path, about: dict) -> None:
    """Leaves the pictures in the folder, whole or not at all: the forge-look job may be reading."""
    folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder.parent, prefix=".new-", ignore_cleanup_errors=True) as made:
        pages = []
        for number, (page, picture, missing) in enumerate(taken.pages):
            if picture is not None:
                (Path(made) / f"{number}.png").write_bytes(picture)
            pages.append({"path": page, "file": f"{number}.png" if picture is not None else None,
                          "missing": missing})
        (Path(made) / LOOK_FILE).write_text(json.dumps({
            **about, "taken_at": time.time(), "problem": taken.problem, "pages": pages,
            "left_out": taken.left_out}))
        if folder.exists():
            shutil.rmtree(folder)
        Path(made).rename(folder)


async def _main(args) -> int:
    checkout, folder = args.checkout.expanduser().resolve(), args.keep.expanduser()
    try:
        site = await site_of("git", checkout, "HEAD")
        if site is None:
            raise PagesError(f"{checkout.name} has no {SITE_FILE}")
        pages = args.page or list(site.pages)[:MOST_PAGES]
        if unknown := [page for page in pages if page not in site.pages]:
            raise PagesError(f"{SITE_FILE} has no page {', '.join(unknown)}")
        taken = await take(checkout, site, pages, look_browser=args.browser)
    except PagesError as e:
        print(f"No pictures: {e}", file=sys.stderr)
        return 1
    if taken.problem:
        print(taken.problem, file=sys.stderr)
        return 1
    folder.mkdir(parents=True, exist_ok=True)
    for page, picture, missing in taken.pages:
        name = (page.strip("/").replace("/", "-") or "home") + ".png"
        if picture is not None:
            (folder / name).write_bytes(picture)
        print(f"{page}: {folder / name if picture is not None else 'no picture'}"
              + (f" (no made-up answer for {', '.join(missing)})" if missing else ""))
    return 0 if all(picture is not None for _, picture, _ in taken.pages) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pages", description="Pictures of a site's pages, with made-up data.")
    parser.add_argument("checkout", type=Path, help="a checkout with its node_modules installed")
    parser.add_argument("--keep", type=Path, required=True, help="the folder to put the pictures in")
    parser.add_argument("--page", action="append", help=f"one of {SITE_FILE}'s pages; may be repeated")
    parser.add_argument("--browser", default="google-chrome", help="the Chrome to use")
    return asyncio.run(_main(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
