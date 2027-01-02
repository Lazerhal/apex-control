"""Pictures of the pages a Forge PR changes: src/forge_worker/pages.py, look_inside.py (what runs in
the sandbox) and src/forge_look.py (what is said on the PR). The browser is a small script, the
sandbox one that only moves the paths, and the site a made-up one; the real three aren't in CI."""
import asyncio
import base64
import json
import os
import re
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import browser, forge_look, llm, vision
from src.forge_worker import look_inside, pages
from src.forge_worker.worker import GROK_MODEL, LITE_MODEL
from tests.test_forge_worker import (  # noqa: F401
    apx, cr_row, engine, fakes, git, git_identity, repo, settings, worker, worker_events)
from tests.test_site_look import BLANK, FINE, reader
from tests.test_vision import png

ROOT = Path(__file__).parent.parent
SITE = {
    "about": "x", "folder": "web", "ignore": ["tests/"], "port": 0, "answers": "answers.json",
    "build": [], "serve": ["python3", "site.py"], "api": "/api/proxy",
    "storage": {"token": "made-up"}, "pages": {"/": ["index"], "/shop": ["shop/"]}}
SERVER = '''import http.server, sys
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"<html><head lang=x><title>Shop</title></head>" + self.path.encode() + b"</html>"
        self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_HEAD(self):
        self.send_response(200); self.end_headers()
    def log_message(self, *a): pass
http.server.HTTPServer(("127.0.0.1", {port}), H).serve_forever()
'''


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def program(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def site_file(**changes) -> str:
    return json.dumps({**SITE, "port": 3000, **changes})


# ── forge-pages.json ──────────────────────────────────────────────

def test_the_dashboards_own_file():
    site = pages.read_site((ROOT / pages.SITE_FILE).read_text())
    folder = ROOT / site.folder
    assert (folder / site.answers).is_file()
    # Every page of the dashboard can be pictured, and no other is named
    there = {"/" + str(p.parent.relative_to(folder / "app")).strip(".") for p in folder.glob("app/**/page.tsx")}
    assert {re.sub("/example$", "/[id]", page) for page in site.pages} == there - {"/"}
    # The answers' own page: the one the made-up project has
    assert "/api/projects/{id}" in json.loads((folder / site.answers).read_text())["answers"]


@pytest.mark.parametrize("changes, part", [
    ({"folder": "../x"}, "folder"), ({"folder": "/etc"}, "folder"), ({"answers": ""}, "answers"),
    ({"serve": []}, "serve"), ({"build": "npm run build"}, "build"), ({"port": 80}, "port"),
    ({"port": pages.FRONT_PORT}, "port"), ({"port": True}, "port"), ({"api": "/"}, "api"),
    ({"pages": {}}, "pages"), ({"pages": {"shop": ["x"]}}, "pages"), ({"pages": {"/shop": []}}, "pages"), ({"storage": {"a": 1}}, "storage"),
    ({"more": 1}, "not in the form"),
])
def test_a_wrong_file_says_what_is_wrong(changes, part):
    with pytest.raises(pages.PagesError, match=part):
        pages.read_site(site_file(**changes))
    with pytest.raises(pages.PagesError, match="not in the form"):
        pages.read_site("[]")


FILES = {
    "index.tsx": "import { a } from './lib/all'; import Cart from '@/parts/cart';",
    "shop/page.tsx": "import x from '../lib/shop';\nconst y = import('@/lib/all.ts');",
    "lib/shop.ts": "export * from './deep'", "lib/deep/index.ts": "", "lib/all.ts": "", "parts/cart.tsx": "",
    "globals.css": "", "answers.json": "", "tests/a.mjs": ""}


def choose(tmp_path, changed, files=FILES, **changes):
    for name, text in files.items():
        (tmp_path / "web" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "web" / name).write_text(text)
    site = pages.read_site(site_file(**changes))
    return pages.pages_for(site, changed, pages.used_by(tmp_path, site, set(files)))


@pytest.mark.parametrize("changed, expected", [
    (["README.md", "src/x.py"], []), (["web/tests/a.mjs", "web/answers.json"], []),
    (["web/shop/page.tsx"], ["/shop"]), (["web/lib/deep/index.ts"], ["/shop"]), (["web/parts/cart.tsx"], ["/"]),
    (["web/lib/all.ts"], ["/", "/shop"]),
    (["web/globals.css"], ["/"]), (["web/lib/gone.ts"], ["/"]),  # maybe they all use it: the first page
    (["website/shop/a.tsx"], []),
])
def test_which_pages(tmp_path, changed, expected):
    assert choose(tmp_path, changed) == (expected, [])


def test_a_page_that_lost_one_of_its_files_is_opened(tmp_path):
    # Deleted without the import of it: exactly what breaks the page
    assert choose(tmp_path, ["web/shop/cart.tsx"]) == (["/shop"], [])


def test_a_page_that_was_taken_out_is_not_opened(tmp_path):
    left = {name: text for name, text in FILES.items() if not name.startswith("shop/")}
    assert choose(tmp_path, ["web/shop/page.tsx"], left) == ([], [])


def test_no_more_pages_than_the_model_has_time_for(tmp_path):
    files = {f"{n}/page.tsx": "import '../all.css'" for n in range(9)} | {"all.css": ""}
    many = {"pages": {f"/{n}": [f"{n}/"] for n in range(9)}}
    assert choose(tmp_path, [f"web/{n}/page.tsx" for n in range(6)], files, **many) == (
        ["/0", "/1", "/2", "/3"], ["/4", "/5"])
    assert choose(tmp_path, ["web/all.css"], files, **many) == (["/0"], [])


def test_the_site_is_never_read_through_a_link(tmp_path):
    (tmp_path / "secret.ts").write_text("import './lib/all'")
    (tmp_path / "web" / "shop").mkdir(parents=True)
    (tmp_path / "web" / "shop" / "page.tsx").symlink_to(tmp_path / "secret.ts")
    site = pages.read_site(site_file())
    assert pages.used_by(tmp_path, site, {"shop/page.tsx", "shop/lib/all.ts"})["/shop"] == {
        "shop/page.tsx", "shop/lib/all.ts"}  # both its own; nothing came from the link


# ── The sandbox ───────────────────────────────────────────────────

def test_the_sandbox_has_no_network_and_only_the_site():
    site = pages.read_site(site_file())
    args = pages.sandbox("/usr/bin/bwrap", site, Path("/t/site"), Path("/wt/web/node_modules"),
                         "/home/me/.nvm/v20/bin/node", "/opt/google/chrome/google-chrome", Path("/t/job.json"),
                         Path("/t/out"))
    assert "--unshare-all" in args and "--share-net" not in args and "--clearenv" in args
    assert args[args.index("--cap-drop") + 1] == "ALL"
    binds = [(args[i], args[i + 1], args[i + 2]) for i, a in enumerate(args) if a.endswith(("bind", "bind-try"))]
    # It can write to its copy of the site and to the new folder for the pictures, nothing else
    assert [b[1:] for b in binds if b[0] == "--bind"] == [("/t/site", "/work"), ("/t/out", "/out")]
    assert {b[1] for b in binds if b[0] != "--bind"} == {
        "/usr", "/etc/fonts", "/etc/ld.so.cache", "/home/me/.nvm/v20/bin", "/opt/google/chrome",
        "/wt/web/node_modules", str(pages.INSIDE), "/t/job.json"}
    # Programs of the system's need no bind of their own
    args = pages.sandbox("b", site, Path("/t/site"), Path("/m"), "/usr/bin/node", "/usr/bin/chromium",
                         Path("/j"), Path("/o"))
    assert "/usr/bin" not in args
    # One right in the home folder would take all of that along
    for program in (Path.home() / "google-chrome", Path.home().parent / "chrome"):
        with pytest.raises(pages.PagesError, match="not in a folder of its own"):
            pages.sandbox("b", site, Path("/t/site"), Path("/m"), "/usr/bin/node", str(program), Path("/j"), Path("/o"))


def test_what_the_sandbox_left_is_not_trusted(tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("a file of this PC's")
    out = tmp_path / "out"
    out.mkdir()
    (out / "0.png").symlink_to(secret)
    os.mkfifo(out / "1.png")
    (out / "2.png").write_bytes(b"x" * 11)
    (out / "3.png").mkdir()
    (out / "4.png").write_bytes(b"x" * 10)
    assert [pages.read_out(out / f"{n}.png", 10) for n in range(6)] == [None] * 4 + [b"x" * 10, None]
    for text in ("", "[]", '{"pages": []}', '{"problem": null, "pages": []}', '{"problem": null, "pages": [1]}'):
        (out / "result.json").write_text(text)
        with pytest.raises(pages.PagesError):
            pages.read_result(out, ["/"])
    (out / "result.json").write_text(json.dumps({"problem": "x" * 5000 + " ghp_abcdefgh12345678", "pages": []}))
    problem = pages.read_result(out, ["/"]).problem
    assert len(problem) < 1600 and "ghp_" not in problem
    (out / "result.json").write_text('{"problem": "\\ud800\\u001b[31mred\\nline", "pages": []}')
    assert pages.read_result(out, ["/"]).problem == "red\nline"


def test_a_picture_cut_off_halfway_is_none(tmp_path):
    (tmp_path / "result.json").write_text(json.dumps({"problem": None, "pages": [{"missing": []}] * 3}))
    (tmp_path / "0.png").write_bytes(png())  # Chrome was stopped while it wrote this one
    (tmp_path / "1.png").write_bytes(png() + browser.PNG_END)
    assert pages.read_result(tmp_path, ["/", "/b", "/c"]).pages == [
        ("/", None, []), ("/b", png() + browser.PNG_END, []), ("/c", None, [])]


def test_what_it_writes_is_limited(tmp_path):
    """In a process of its own, since what it starts gets the limit too and nothing can raise it again."""
    code = ("import subprocess, sys; sys.path.insert(0, sys.argv[1]); import look_inside as l\n"
            "l.MAX_FILE_BYTES = 1000; l.hold_back(); l.hold_back()\n"
            "print(open('/proc/self/oom_score_adj').read().strip(), flush=True)\n"
            "sys.exit(subprocess.run([sys.executable, '-c', \"open('big', 'wb').write(b'x' * 50000)\"],"
            " stderr=subprocess.DEVNULL).returncode)")
    done = subprocess.run([sys.executable, "-c", code, str(Path(look_inside.__file__).parent)],
                          cwd=tmp_path, capture_output=True, text=True)
    assert done.returncode != 0 and (tmp_path / "big").stat().st_size <= 1000, done.stderr
    assert done.stdout.strip() == "1000"



def test_a_home_folder_behind_a_link(tmp_path, monkeypatch):
    (tmp_path / "real").mkdir()
    (tmp_path / "home").symlink_to(tmp_path / "real")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    with pytest.raises(pages.PagesError, match="not in a folder of its own"):
        pages.sandbox("b", pages.read_site(site_file()), Path("/t/site"), Path("/m"), "/usr/bin/node",
                      str(tmp_path / "real" / "chrome"), Path("/j"), Path("/o"))


# ── Inside it ─────────────────────────────────────────────────────

def test_dates_move_along():
    made, now = (look_inside.moment(text) for text in ("2026-12-31T06:03:01Z", "2027-01-02T04:33:01Z"))
    old = {"at": "2026-12-31T06:02:07.281243Z", "days": ["2026-12-31"], "n": 3, "text": "on 2026-12-31",
           "bad": "2026-99-99", "plain": "2026-12-31 06:03:01", "zone": "2026-12-31T00:03:01-06:00"}
    assert look_inside.fresh(old, made, now) == {
        "at": "2027-01-02T04:32:07.281243Z", "days": ["2027-01-02"], "n": 3, "text": "on 2026-12-31",
        "bad": "2026-99-99", "plain": "2027-01-02 04:33:01", "zone": "2027-01-01T22:33:01-06:00"}


def test_the_dashboards_answers_are_never_of_the_future():
    kept = json.loads((ROOT / "src/dashboard/page-answers.json").read_text())
    made = look_inside.moment(kept["made_up_at"])

    def times(value):
        if isinstance(value, dict | list):
            return [t for item in (value.values() if isinstance(value, dict) else value) for t in times(item)]
        return [value] if isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT[\d:.]+Z", value) else []
    found = [look_inside.moment(text) for text in times(kept["answers"])]
    assert len(found) > 20 and max(found) <= made < max(found) + timedelta(minutes=1)


def test_which_answer():
    answers = {"/a": 1, "/a/{id}": 2, "/a/{id}/b": 3, "/a/new": 4, "/a.b/{id}": 5}
    assert [look_inside.answer_to(path, answers) for path in (
        "/a", "/a/7", "/a/7/b", "/a/new", "/a/7/c", "/axb/1", "/a/")] == [1, 2, 3, 4, None, None, None]


def test_a_picture_is_answered_as_one():
    front = look_inside.Front({"front_port": 0, "api": "/api/proxy"}, {"/images/{id}": {"id": 1}},
                              {"/images/{id}/file": base64.b64encode(b"\x89PNG\xff").decode()})
    with front:
        threading.Thread(target=front.serve_forever, daemon=True).start()
        at = f"http://127.0.0.1:{front.server_address[1]}/api/proxy/images/7"
        with urllib.request.urlopen(f"{at}/file?small=true") as res:
            assert (res.headers["Content-Type"], res.read()) == ("image/png", b"\x89PNG\xff")
        with urllib.request.urlopen(at) as res:
            assert json.loads(res.read()) == {"id": 1}
        with pytest.raises(urllib.error.HTTPError, match="404"):
            urllib.request.urlopen(urllib.request.Request(f"{at}/file", method="DELETE"))
        front.shutdown()


FAKE_CHROME = '''import sys, urllib.request
shot = next(a for a in sys.argv if a.startswith("--screenshot=")).split("=", 1)[1]
base = sys.argv[-1].split("/", 3)
base = "/".join(base[:3])
page = urllib.request.urlopen(sys.argv[-1]).read().decode()
said = urllib.request.urlopen(base + "/api/proxy/orders?days=3").read().decode()
if sys.argv[-1].endswith("/shop"):
    try:
        urllib.request.urlopen(base + "/api/proxy/nothing`x")
    except Exception:
        pass
open(shot, "wb").write((repr((page, said))).encode() + b"\\0\\0\\0\\0IEND\\xaeB`\\x82")
'''
# Only moves the sandbox's paths to where they are here: it holds nothing in
FAKE_BWRAP = '''import json, os, sys
a = sys.argv[1:]
at = {a[i + 2]: a[i + 1] for i, x in enumerate(a) if x in ("--bind", "--ro-bind")}
job = json.load(open(at["/job.json"]))
for page in job["pages"]:
    page["chrome"] = [arg.replace("/out/", at["/out"] + "/") for arg in page["chrome"]]
moved = at["/job.json"] + ".moved"
json.dump(job, open(moved, "w"))
os.chdir(a[a.index("--chdir") + 1].replace("/work", at["/work"]))
os.execv(sys.executable, [sys.executable, at["/look_inside.py"], moved, at["/out"]])
'''


@pytest.fixture
def site(tmp_path, monkeypatch):
    """A repo with a made-up site, and the programs to picture it with."""
    port, front = free_port(), free_port()
    monkeypatch.setattr(pages, "FRONT_PORT", front)
    monkeypatch.setattr(pages, "START_SECONDS", 20)
    checkout, bin_dir = tmp_path / "checkout", tmp_path / "programs"
    (checkout / "web" / "shop").mkdir(parents=True)
    bin_dir.mkdir()
    (checkout / pages.SITE_FILE).write_text(site_file(port=port, build=["python3", "-c", "print('built')"]))
    (checkout / "web" / "site.py").write_text(SERVER.replace("{port}", str(port)))
    (checkout / "web" / "answers.json").write_text(json.dumps(
        {"made_up_at": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
         "answers": {"/orders": [{"on": (datetime.now(timezone.utc).date() - timedelta(days=2)).isoformat()}]}}))
    (checkout / ".gitignore").write_text("node_modules\n")
    git("init", "-q", "-b", "main", cwd=checkout)
    git("add", "-A", cwd=checkout)
    git("commit", "-q", "-m", "first", cwd=checkout)
    (checkout / "web" / "node_modules").mkdir()
    program(bin_dir / "node", "")
    return {"checkout": checkout, "look_browser": program(bin_dir / "chrome", FAKE_CHROME),
            "bwrap": program(bin_dir / "bwrap", FAKE_BWRAP), "npm": str(bin_dir / "npm")}


async def take(site, *wanted) -> pages.Taken:
    programs = {name: site[name] for name in ("look_browser", "bwrap", "npm")}
    found = await pages.site_of("git", site["checkout"], "HEAD")
    return await pages.take(site["checkout"], found, list(wanted), **programs)


async def test_pictures_of_a_made_up_site(site):
    (site["checkout"] / "web" / "site.py").write_text("not committed, so not what is pictured")
    taken = await take(site, "/", "/shop")
    assert taken.problem is None
    (home, home_picture, none), (shop, shop_picture, missing) = taken.pages
    assert (home, shop, none, missing) == ("/", "/shop", [], ["GET /nothingx"])
    # Signed in before the page's own code, with its data as if made up today
    assert b"<head lang=x><script>window.EventSource=class" in home_picture
    assert b'};localStorage.setItem("token","made-up");</script><title>' in home_picture
    assert datetime.now(timezone.utc).date().isoformat().encode() in home_picture
    assert b"/shop</html>" in shop_picture
    assert not (site["checkout"] / "web" / ".next").exists()


async def test_a_site_in_the_repos_top_folder(site):
    top = site["checkout"] / "web"
    (top / pages.SITE_FILE).write_text(json.dumps(
        {**json.loads((site["checkout"] / pages.SITE_FILE).read_text()), "folder": "."}))
    (top / "shop" / "page.tsx").write_text("x")
    (top / ".gitignore").write_text("node_modules\n")
    git("init", "-q", "-b", "main", cwd=top)
    git("add", "-A", cwd=top)
    git("commit", "-q", "-m", "first", cwd=top)
    found = await pages.site_of("git", top, "HEAD")
    assert await pages.choose("git", top, found, ["shop/page.tsx"]) == (["/shop"], [])
    taken = await take({**site, "checkout": top}, "/")
    assert taken.problem is None and taken.pages[0][1]


async def change(site, name: str, text: str):
    (site["checkout"] / name).write_text(text)
    git("commit", "-q", "-am", "change", cwd=site["checkout"])


async def test_a_site_that_does_not_build_or_start_says_so(site):
    was = json.loads((site["checkout"] / pages.SITE_FILE).read_text())
    await change(site, pages.SITE_FILE, json.dumps(
        {**was, "build": ["python3", "-c", "print('Type error on line 3'); raise SystemExit(1)"]}))
    assert "did not build (exit code 1)" in (problem := (await take(site, "/")).problem)
    assert problem.endswith("Type error on line 3\n")
    await change(site, pages.SITE_FILE, json.dumps({**was, "serve": ["python3", "-c", "print('no port')"]}))
    assert "did not start" in (problem := (await take(site, "/")).problem) and "no port" in problem


async def test_what_is_missing_is_named(site):
    for name, part in (("look_browser", "FORGE_LOOK_BROWSER"), ("bwrap", "bubblewrap")):
        with pytest.raises(pages.PagesError, match=part):
            await take({**site, name: "/nowhere/program"}, "/")
    (site["checkout"] / "web" / "node_modules").rmdir()
    with pytest.raises(pages.PagesError, match="no node_modules"):
        await take(site, "/")


def test_by_hand(site, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("PATH", f"{Path(site['bwrap']).parent}:{os.environ['PATH']}")
    keep = tmp_path / "kept"
    args = [str(site["checkout"]), "--keep", str(keep), "--browser", site["look_browser"]]
    assert pages.main([*args, "--page", "/shop"]) == 0
    assert "/shop: " in (out := capsys.readouterr().out) and "no made-up answer" in out
    assert (keep / "shop.png").is_file()
    assert pages.main([*args, "--page", "/other"]) == 1
    assert "has no page /other" in capsys.readouterr().err


# ── The worker ────────────────────────────────────────────────────

@pytest.fixture
async def with_site(client, db, repo, apx, settings, fakes, monkeypatch):  # noqa: F811
    """A request whose project has a site, with the taking of the pictures itself made up."""
    (repo["seed"] / pages.SITE_FILE).write_text(site_file())
    (repo["seed"] / "web" / "shop").mkdir(parents=True)
    (repo["seed"] / "web" / "shop" / "page.tsx").write_text("first")
    git("add", ".", cwd=repo["seed"])
    git("commit", "-q", "-m", "site", cwd=repo["seed"])
    git("push", "-q", "origin", "HEAD:main", cwd=repo["seed"])
    settings.look_browser = "/usr/bin/google-chrome"
    asked = []

    async def fake(checkout, site, wanted, **programs):
        asked.append((checkout, wanted, programs))
        if isinstance(fake.answer, Exception):
            raise fake.answer
        return pages.Taken(pages=[(page, png(), []) for page in wanted])
    fake.answer = None
    monkeypatch.setattr(pages, "take", fake)
    fake.asked, fake.kept = asked, settings.worktree_root / pages.PICTURES_DIR
    return fake


async def build(client, worker, fakes, name="web/shop/page.tsx"):  # noqa: F811
    fakes.claude(write={name: "changed\n"})
    res = await client.post("/api/change-requests", json={"project": "APX", "text": "Change the shop"})
    assert res.status_code == 201, res.text
    assert await worker.run_once() is True


async def test_the_worker_leaves_pictures_of_the_changed_pages(client, db, worker, fakes, with_site):  # noqa: F811
    await build(client, worker, fakes)
    row = await cr_row(db)
    assert row["status"] == "review", row["error"]
    ((_, wanted, programs),) = with_site.asked
    assert wanted == ["/shop"] and programs["look_browser"] == "/usr/bin/google-chrome"
    (folder,) = with_site.kept.iterdir()
    look = json.loads((folder / pages.LOOK_FILE).read_text())
    assert re.fullmatch(r"APX-1\.\d{19}", folder.name) and look["pr"].endswith("/pull/7") and re.fullmatch("[0-9a-f]{40}", look["commit"])
    assert look["pages"] == [{"path": "/shop", "file": "0.png", "missing": []}]
    assert (folder / "0.png").read_bytes() == png() and stat.S_IMODE(folder.stat().st_mode) == 0o700


async def test_a_request_cancelled_while_its_pr_opened_gets_no_pictures(client, db, worker, fakes,  # noqa: F811
                                                                       with_site, monkeypatch):
    publish = worker.publish

    async def cancelled(*args):
        opened = await publish(*args)
        await db.execute("update change_requests set status = 'cancelled'")
        return opened
    monkeypatch.setattr(worker, "publish", cancelled)
    await build(client, worker, fakes)
    assert (await cr_row(db))["status"] == "cancelled" and with_site.asked == []


@pytest.mark.parametrize("model", [LITE_MODEL, GROK_MODEL])
async def test_builders_that_install_no_packages_get_no_pictures(client, db, worker, fakes, with_site,  # noqa: F811
                                                                 monkeypatch, model):
    opened = worker.build

    async def by_another(job):
        await opened(job)
        assert job.pr_url
        job.model = model
    monkeypatch.setattr(worker, "build", by_another)
    await build(client, worker, fakes)
    assert with_site.asked == []


async def test_a_site_that_fills_the_disk_is_stopped(tmp_path, monkeypatch):
    free, stopped = [100 * 1024 ** 3], []
    monkeypatch.setattr(pages.shutil, "disk_usage", lambda folder: SimpleNamespace(free=free[0]))

    async def running(seconds):
        try:
            await asyncio.sleep(seconds)
            return "done"
        except asyncio.CancelledError:
            stopped.append(True)
            raise
    assert await pages.while_it_fits(tmp_path, running(0)) == "done" and not stopped
    task = asyncio.create_task(pages.while_it_fits(tmp_path, running(60)))
    await asyncio.sleep(0)
    free[0] -= pages.MAX_DISK_BYTES + 1
    with pytest.raises(pages.PagesError, match="the disk lost more than 4 GB"):
        await task
    assert stopped == [True]
    monkeypatch.setattr(pages, "free_memory", lambda: pages.MIN_FREE_MEMORY - 1)
    with pytest.raises(pages.PagesError, match="short of memory"):
        await pages.while_it_fits(tmp_path, running(60))
    assert stopped == [True, True]


def test_the_memory_left_is_read():
    assert 0 < pages.free_memory() < 2 ** 50


async def test_no_pictures_never_fail_a_request(client, db, worker, fakes, with_site):  # noqa: F811
    for number, problem in enumerate((pages.PagesError("no Chrome"), RuntimeError("x")), 1):
        with_site.answer = problem
        await build(client, worker, fakes)
        assert (await cr_row(db, f"APX-{number}"))["status"] == "review"
    assert not with_site.kept.exists()


async def test_a_page_whose_file_moved_away_is_pictured(client, db, worker, fakes, with_site, repo):  # noqa: F811
    (repo["seed"] / "web" / "index.tsx").write_text("a page long enough to be seen as moved\n" * 9)
    (repo["seed"] / "web" / "index.css").write_text("x")  # the page itself is still there
    git("add", ".", cwd=repo["seed"])
    git("commit", "-q", "-m", "home", cwd=repo["seed"])
    git("push", "-q", "origin", "HEAD:main", cwd=repo["seed"])
    publish = worker.publish

    async def moved(job, *args):
        git("mv", "web/index.tsx", "web/shop/list.tsx", cwd=job.worktree)
        git("add", "-A", cwd=job.worktree)
        git("commit", "-q", "-m", "move", cwd=job.worktree)
        return await publish(job, *args)
    worker.publish = moved
    await build(client, worker, fakes, "docs.md")
    ((_, wanted, _),) = with_site.asked
    assert wanted == ["/", "/shop"]


async def test_when_no_pictures_are_taken(client, db, worker, fakes, with_site, settings):  # noqa: F811
    await build(client, worker, fakes, "docs.md")  # nothing of the site
    settings.look_browser = ""
    await build(client, worker, fakes)
    assert with_site.asked == [] and not with_site.kept.exists()
    settings.look_browser = "chrome"
    await build(client, worker, fakes, "web/package.json")  # needs packages that aren't installed
    assert with_site.asked == []
    (folder,) = with_site.kept.glob("APX-3.*")
    look = json.loads((folder / pages.LOOK_FILE).read_text())
    assert "packages change" in look["problem"] and look["pages"] == []


# ── What is said on the PR ────────────────────────────────────────

THE_PR = "https://github.com/example/shop/pull/7"
COMMIT = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
async def left(client, db, apx, tmp_path, monkeypatch):  # noqa: F811
    """Leaves pictures as the worker does, for a request in review; .posts is what went on PRs."""
    from src.config import get_settings
    top = tmp_path / "pictures"
    monkeypatch.setattr(get_settings(), "forge_pictures_dir", str(top))

    async def gh(*args):
        if args[0] == "api":
            if args[1] == "repos/example/shop/pulls/7":
                if left.meanwhile:
                    await left.meanwhile()
                return json.dumps({"state": left.state})
            if left.meanwhile:
                await left.meanwhile()
            asked = re.fullmatch(r"repos/example/shop/issues/7/comments\?since=\d{4}-\d\d-\d\dT[\d:]{8}Z"
                                 r"&per_page=100&page=(\d+)", args[1])
            if asked[1] == "1":
                return json.dumps([{"body": "Looks good"}, {"body": None}] * 50)
            return json.dumps([{"body": text.replace("\n", "\r\n")} for *_, text in left.posts])
        assert args[:2] == ("pr", "comment")
        if left.fails is True:
            raise forge_look.ReviewError("gh pr comment failed: down")
        left.posts.append((args[2], args[4], Path(args[6]).read_text()))
        if left.fails:  # "after": GitHub has it, and gh broke off
            raise forge_look.ReviewError("gh pr comment failed: timed out")
        return ""
    monkeypatch.setattr(forge_look, "gh", gh)

    async def left(taken, status="review"):
        res = await client.post("/api/change-requests", json={"project": "APX", "text": "x"})
        key = res.json()["key"]
        await db.execute("update change_requests set status = $1, pr_url = $2 where key = $3", status,
                         THE_PR, key)
        pages.keep(taken, top / f"{key}.1", {"pr": THE_PR, "commit": COMMIT})
        return top / f"{key}.1"
    left.posts, left.fails, left.top, left.state, left.meanwhile = [], False, top, "open", None
    return left


SHOP = pages.Taken(pages=[("/", png(), []), ("/shop", png(), ["GET /x"]), ("/cart", None, [])])


async def test_one_comment_says_it_all_and_the_pictures_go(left, db):
    folder = await left(SHOP)
    said = {"broken": True, "problems": ["@everyone see [this](https://evil.example)", "Two pictures are missing."]}
    assert await forge_look.run(reader=reader(FINE, said)) == 1
    ((number, repo_name, text),) = left.posts
    assert (number, repo_name) == ("7", "example/shop") and not folder.exists()
    assert "at 0123456" in text and "often wrong" in text
    assert "- `/`: nothing looks broken.\n" in text and "- `/cart`: no picture could be taken." in text
    assert "- `/shop`: looks broken." in text and "Two pictures are missing. It asked for" in text
    # What a page says can make no link and call nobody
    assert "@" not in text and "[this](" not in text and "https://evil" not in text
    event = await db.fetchrow("select payload::text p, module from events where kind = 'forge.pages_looked'")
    assert '"broken": 1' in event["p"] and "missing" not in event["p"] and event["module"] == "forge"


async def test_a_site_that_did_not_build_needs_no_model(left):
    await left(pages.Taken(problem="The site did not build.\n```\n@coderabbitai review"))
    assert await forge_look.run(reader=reader()) == 1
    ((_, _, text),) = left.posts
    assert "No pictures were taken." in text and text.count("```") == 2 and "@" not in text


async def test_two_runs_never_post_the_same(left):
    folder = await left(SHOP)
    with forge_look.alone(left.top) as free:
        assert free and await forge_look.run(reader=reader()) == 0
    assert folder.exists() and left.posts == []
    assert await forge_look.run(reader=reader(FINE, FINE)) == 1  # and the lock is gone after


async def test_a_hold_leaves_them_for_later(left):
    folder = await left(SHOP)
    assert await forge_look.run(reader=reader(FINE, llm.GpuHeldError("gaming"))) == 0
    assert folder.exists() and left.posts == []
    # The page before the hold isn't read again
    assert await forge_look.run(reader=reader(FINE)) == 1 and len(left.posts) == 1


async def test_a_hold_does_not_keep_back_what_needs_no_model(left):
    waits = await left(SHOP)
    await left(SHOP)
    failed = await left(pages.Taken(problem="The site did not build."))
    assert await forge_look.run(reader=reader(llm.GpuHeldError("gaming"))) == 1
    assert "did not build" in left.posts[0][2] and waits.exists() and not failed.exists()


async def test_a_model_that_is_away_uses_up_no_pictures(left):
    folder = await left(SHOP)
    with pytest.raises(forge_look.LookError, match="APX-1: The picture could not be read"):
        await forge_look.run(reader=reader(*[llm.ProviderError("LiteLLM returned 503")] * 2))
    assert folder.exists() and left.posts == []


async def test_one_picture_that_cannot_be_read_is_said(left):
    await left(SHOP)
    await forge_look.run(reader=reader(llm.ProviderError("vision timed out"), FINE))
    assert "- `/`: not read (The picture could not be read: vision timed out)." in left.posts[0][2]


async def test_a_model_that_cannot_tell_is_said_and_not_asked_for_two_days(left):
    folder = await left(pages.Taken(pages=[("/", png(), [])]))
    assert await forge_look.run(reader=reader({"broken": True, "problems": []})) == 1
    assert "- `/`: the model could not tell whether it looks broken." in left.posts[0][2] and not folder.exists()


async def test_a_comment_that_did_not_go_is_tried_again(left):
    folder = await left(SHOP)
    left.fails = True
    with pytest.raises(forge_look.LookError, match="APX-1"):
        await forge_look.run(reader=reader(FINE, FINE))
    # The next one has its turn first, and the pictures are not read again
    second = await left(SHOP)
    os.utime(second / pages.LOOK_FILE, (1, 1))
    with pytest.raises(forge_look.LookError, match="APX-2"):
        await forge_look.run(reader=reader(FINE, FINE))
    left.fails = False
    os.utime(folder / pages.LOOK_FILE, (1, 1))
    assert await forge_look.run(reader=reader()) == 1 and not folder.exists()
    look = json.loads((second / pages.LOOK_FILE).read_text())
    look["taken_at"] = time.time() - forge_look.KEPT_SECONDS - 60
    (second / pages.LOOK_FILE).write_text(json.dumps(look))
    assert await forge_look.run(reader=reader()) == 0 and not second.exists() and len(left.posts) == 1


async def test_a_comment_that_got_through_after_all_is_not_posted_twice(left):
    folder = await left(SHOP)
    left.fails = "after"
    with pytest.raises(forge_look.LookError, match="timed out"):
        await forge_look.run(reader=reader(FINE, FINE))
    left.fails = False
    assert await forge_look.run(reader=reader()) == 1
    assert len(left.posts) == 1 and not folder.exists()


@pytest.mark.parametrize("change", ["merged", "closed on GitHub", "built once more", "another PR"])
async def test_what_changed_while_the_model_read(left, db, change):
    folder = await left(SHOP)
    newer = left.top / "APX-1.20"
    model = reader(FINE, FINE)
    problems = model.problems

    async def meanwhile(picture):
        if change == "merged":
            await db.execute("update change_requests set status = 'merged'")
        elif change == "closed on GitHub":  # APEX hasn't heard of it yet
            left.state = "closed"
        elif change == "another PR":
            await db.execute("update change_requests set pr_url = $1", THE_PR + "0")
        elif not newer.exists():
            pages.keep(SHOP, newer, {"pr": THE_PR, "commit": "f" * 40})
        return await problems(picture)
    model.problems = meanwhile
    assert await forge_look.run(reader=model) == 0 and left.posts == [] and not folder.exists()
    if change == "built once more":  # those get the comment
        assert await forge_look.run(reader=reader(FINE, FINE)) == 1
        assert "at fffffff" in left.posts[0][2] and not newer.exists()


async def test_a_removed_projects_pictures_wait_for_it(left, db):
    folder = await left(SHOP)
    model = reader(FINE, FINE)
    problems = model.problems

    async def meanwhile(picture):
        await db.execute("update projects set deleted_at = now()")
        return await problems(picture)
    model.problems = meanwhile
    assert await forge_look.run(reader=model) == 0  # removed while the model read
    assert await forge_look.run(reader=reader()) == 0  # and before a run
    assert left.posts == [] and folder.exists()
    await db.execute("update projects set deleted_at = null")
    assert await forge_look.run(reader=reader()) == 1 and len(left.posts) == 1 and not folder.exists()


async def test_what_changed_while_github_answered(left, db):
    folder = await left(SHOP)
    left.meanwhile = lambda: db.execute("update change_requests set status = 'queued', pr_url = null")
    assert await forge_look.run(reader=reader(FINE, FINE)) == 0 and left.posts == [] and not folder.exists()


async def test_what_changed_while_an_earlier_comment_was_looked_for(left, db):
    folder = await left(SHOP)
    left.fails = True
    with pytest.raises(forge_look.LookError):
        await forge_look.run(reader=reader(FINE, FINE))
    left.fails, left.state = False, "open"

    async def meanwhile():
        left.meanwhile = None  # only while the comments are read, which come first
        await db.execute("update change_requests set status = 'queued', pr_url = null")
    left.meanwhile = meanwhile
    assert await forge_look.run(reader=reader()) == 0 and left.posts == [] and not folder.exists()


async def test_pages_past_the_limit_are_named(left):
    await left(pages.Taken(pages=[("/", png(), [])], left_out=["/shop", "/cart"]))
    await forge_look.run(reader=reader(FINE))
    assert "- Changed too, but not looked at: `/shop`, `/cart`." in left.posts[0][2]


async def test_the_dashboards_pages_are_followed():
    """The dashboard's own imports are found: Reuse and Scout show what the Findings page's helpers
    make."""
    site = pages.read_site((ROOT / pages.SITE_FILE).read_text())
    chosen = await pages.choose("git", ROOT, site, ["src/dashboard/lib/findings.ts"])
    assert {"/dashboard/findings", "/dashboard/reuse", "/dashboard/scout"} <= {*chosen[0], *chosen[1]}


async def test_the_others_are_deleted_or_left_alone(left):
    merged = await left(SHOP, status="merged")
    broken = await left(SHOP)
    (broken / pages.LOOK_FILE).write_text("{}")
    assert await forge_look.run(dry_run=True, reader=reader()) == 0 and broken.exists()
    other = left.top / "notes"
    other.mkdir()
    assert await forge_look.run(reader=reader()) == 0
    assert not merged.exists() and not broken.exists() and other.exists()


async def test_the_job(left, monkeypatch, capsys):
    from src.scheduler.jobs import JOBS
    assert await forge_look.run_job() == "skipped"  # no pictures, no folder even
    folder = await left(SHOP)
    monkeypatch.setattr(vision, "make_reader", lambda batch=False: reader(FINE, BLANK, FINE, BLANK))
    assert await forge_look.run(dry_run=True) == 1
    assert "The page is blank." in capsys.readouterr().out and folder.exists() and left.posts == []
    assert await forge_look.run_job() is None and len(left.posts) == 1
    (spec,) = [j for j in JOBS if j.id == "forge-look"]
    worst = forge_look.MOST_PER_RUN * pages.MOST_PAGES * (vision.GPU_WAIT_SECONDS + llm.MODELS["vision"].deadline)
    assert spec.timeout_seconds > worst


def test_both_sides_mean_the_same_folder():
    from src.config import Settings
    from src.forge_worker.settings import WorkerSettings
    root = WorkerSettings.model_fields["worktree_root"].default
    assert Path(Settings.model_fields["forge_pictures_dir"].default).expanduser() == root / pages.PICTURES_DIR
