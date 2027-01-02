"""Oracle's daily look at the live pages (src/site_look.py) and the pictures it is based on
(src/browser.py). The browser is a small script, the model a fake one, and every site is made up."""
import asyncio
import json
import os
import stat
import sys
from datetime import date
from types import SimpleNamespace

import httpx
import pytest

from src import browser, llm, site_look, vision
from src.site_look import Page
from tests import test_vision

ONE, TWO = "https://one.example.com/", "https://two.example.com/shop"
HOME = "home.example.com"  # a public name that somebody pointed at the router


def png():
    return test_vision.png() + browser.PNG_END


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    """No real look-up: every name has a public address but HOME, and .invalid ones have none."""
    async def getaddrinfo(self, host, port, **options):
        if host.endswith(".invalid"):
            raise OSError("no such name")
        return [(None, None, None, "", (address, 0)) for address in
                (["93.184.215.14", "192.168.1.1"] if host == HOME else ["93.184.215.14"])]
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)


# ── The addresses ─────────────────────────────────────────────────

@pytest.mark.parametrize("url", [ONE, TWO, " https://example.com ", "http://93.184.215.14/x",
                                 "https://example.com:8443/a?b=c#d"])
def test_pages_on_the_internet(url):
    assert browser.public_page(url) == url.strip()


@pytest.mark.parametrize("url", [
    None, "", "example.com", "ftp://example.com", "file:///etc/passwd", "javascript:alert(1)",
    "http://localhost:3000", "http://127.0.0.1", "http://127.1", "http://0x7f.0.0.1", "http://[::1]/",
    "http://192.168.1.5", "http://10.0.0.2:8000", "http://169.254.169.254/", "http://nas.local",
    "http://ollama.internal:11434", "https://me:secret@example.com", "https://exa mple.com",
    "https://example.com/\nx", "https://10.0.0.1\\.example.com/", "https://example.com/>x", "https://example.com:port", "--version", "https://" + "a" * 500 + ".com"])
def test_other_addresses_are_not_opened(url):
    assert browser.public_page(url) is None


# ── The browser ───────────────────────────────────────────────────

@pytest.fixture
def fake_chrome(tmp_path):
    """A program that writes its arguments and what it can see beside it, and a picture when told."""
    def make(body: str) -> str:
        path = tmp_path / "chrome"
        path.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                        "shot = next(a for a in sys.argv if a.startswith('--screenshot=')).split('=', 1)[1]\n"
                        f"open({str(tmp_path / 'seen.json')!r}, 'w').write(json.dumps("
                        "[sys.argv[1:], dict(os.environ), shot]))\n" + body)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return str(path)
    make.seen = lambda: json.loads((tmp_path / "seen.json").read_text())
    return make


async def test_a_picture_is_taken_with_an_empty_profile(fake_chrome, monkeypatch):
    monkeypatch.setenv("LITELLM_APEX_KEY", "sk-not-for-a-browser")
    program = fake_chrome(f"open(shot, 'wb').write({png()!r})\n")
    assert await browser.take(program, ONE) == png()
    args, env, shot = fake_chrome.seen()
    assert args[-1] == ONE and "--headless=new" in args and "--no-sandbox" not in args
    # All it loads goes through the proxy, localhost too; it is gone with the browser
    (proxy,) = [a.split("=", 1)[1] for a in args if a.startswith("--proxy-server=")]
    assert "--proxy-bypass-list=<-loopback>" in args
    assert "--webrtc-ip-handling-policy=disable_non_proxied_udp" in args  # UDP knows no proxy
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", int(proxy.rsplit(":", 1)[1]))
    (profile,) = [a.split("=", 1)[1] for a in args if a.startswith("--user-data-dir=")]
    # Both were in a folder of their own, which is gone
    assert os.path.dirname(profile) == os.path.dirname(shot) and not os.path.exists(os.path.dirname(shot))
    assert "LITELLM_APEX_KEY" not in env  # it gets none of APEX's settings


async def test_a_browser_that_takes_none(fake_chrome, monkeypatch, tmp_path):
    with pytest.raises(browser.BrowserError, match="^the browser took no picture$"):
        await browser.take(fake_chrome("sys.exit('secret words of the page')\n"), ONE)
    monkeypatch.setattr(browser, "TIMEOUT_SECONDS", 0.5)
    with pytest.raises(browser.BrowserError, match="took no picture in 0.5 seconds"):
        await browser.take(fake_chrome("import time; time.sleep(30)\n"), ONE)
    # Stopped halfway through writing it
    with pytest.raises(browser.BrowserError, match="took no picture in 0.5 seconds"):
        await browser.take(fake_chrome(f"open(shot, 'wb').write({png()[:-6]!r})\nimport time; time.sleep(30)\n"), ONE)
    for program in ("", str(tmp_path / "missing")):
        with pytest.raises(browser.BrowserError, match="names no program"):
            await browser.take(program, ONE)
    with pytest.raises(browser.BrowserError, match="not the address"):
        await browser.take(program, "http://127.0.0.1:8000")


# ── The way out ───────────────────────────────────────────────────

@pytest.mark.parametrize("host", ["127.0.0.1", "192.168.1.1", "100.64.0.1", "::1", "::ffff:127.0.0.1",
                                  "169.254.169.254", HOME])
async def test_an_address_inside_is_never_used(host):
    with pytest.raises(browser.BrowserError, match="not on the internet"):
        await browser.addresses(host)


async def test_addresses_outside():
    assert await browser.addresses("93.184.215.14") == ["93.184.215.14"]
    assert await browser.addresses("one.example.com") == ["93.184.215.14"]


@pytest.fixture
async def server(monkeypatch):
    """A made-up site here, that the proxy takes for one on the internet under site.example.com."""
    heads = []

    async def serve(reader, writer):
        heads.append((await reader.readuntil(b"\r\n\r\n")).decode())
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello")
        await writer.drain()
        await reader.read()  # until the other side goes
        writer.close()
    listening = await asyncio.start_server(serve, "127.0.0.1", 0)
    real = browser.addresses

    async def addresses(host):
        return ["127.0.0.1"] if host == "site.example.com" else await real(host)
    monkeypatch.setattr(browser, "addresses", addresses)
    yield SimpleNamespace(heads=heads, port=listening.sockets[0].getsockname()[1])
    listening.close()


async def test_the_proxy_leads_out(server):
    async with browser.only_out() as proxy:
        async with httpx.AsyncClient(proxy=proxy, trust_env=False) as client:
            res = await client.get(f"http://site.example.com:{server.port}/a?b=c")
            assert res.text == "hello"
        # What https uses: a tunnel, whatever goes through it
        reader, writer = await asyncio.open_connection("127.0.0.1", int(proxy.rsplit(":", 1)[1]))
        writer.write(f"CONNECT site.example.com:{server.port} HTTP/1.1\r\n\r\n".encode())
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200 ")
        writer.write(b"any bytes\r\n\r\n")
        assert (await reader.read(100)).endswith(b"hello")
    assert await reader.read() == b""  # what was open ends with the proxy
    writer.close()
    first, second = server.heads
    assert first.startswith("GET /a?b=c HTTP/1.1\r\nConnection: close\r\n") and second == "any bytes\r\n\r\n"
    assert first.lower().count("connection:") == 1 and f"Host: site.example.com:{server.port}" in first


@pytest.mark.parametrize("asked", ["GET http://127.0.0.1:{port}/ HTTP/1.1", "GET http://localhost:{port}/ HTTP/1.1",
                                   "CONNECT 127.0.0.1:{port} HTTP/1.1", "CONNECT [::1]:{port} HTTP/1.1",
                                   f"GET http://{HOME}/ HTTP/1.1", f"CONNECT {HOME}:443 HTTP/1.1",
                                   "GET /etc/passwd HTTP/1.1", "GET file:///etc/passwd HTTP/1.1",
                                   "CONNECT site.example.com:port HTTP/1.1", "hello"])
async def test_the_proxy_leads_nowhere_else(server, monkeypatch, asked):
    async def getaddrinfo(self, host, port, **options):
        return [(None, None, None, "", (address, 0)) for address in
                {"localhost": ["127.0.0.1"], HOME: ["93.184.215.14", "127.0.0.1"]}[host]]
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)
    async with browser.only_out() as proxy:
        reader, writer = await asyncio.open_connection("127.0.0.1", int(proxy.rsplit(":", 1)[1]))
        writer.write(asked.format(port=server.port).encode() + b"\r\n\r\n")
        assert await reader.read() == b""
        writer.close()
    assert server.heads == []


async def test_only_ipv4_since_ipv6_at_home_looks_like_the_internet(monkeypatch):
    async def getaddrinfo(self, host, port, **options):
        return [(None, None, None, "", (address, 0)) for address in
                {"both.example.com": ["2606:4700::1111", "93.184.215.14"], "six.example.com": ["2606:4700::1111"],
                 "odd.example.com": ["93.184.215.14", "fd00::1"]}[host]]
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)
    assert await browser.addresses("both.example.com") == ["93.184.215.14"]
    for host in ("six.example.com", "2606:4700::1111", "odd.example.com"):
        with pytest.raises(browser.BrowserError):  # not looked at, which is not "does not answer"
            await browser.addresses(host)


# ── What the model says about a page ──────────────────────────────

class FakeModel:
    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    async def complete(self, system, user, **options):
        self.asked.append((user, options))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return json.dumps(answer)


async def yes():
    return True


def reader(*answers):
    return vision.Reader(FakeModel(*answers), yes)


FINE = {"broken": False, "problems": []}
BLANK = {"broken": True, "problems": ["The page is blank."]}


async def test_problems_on_a_page():
    r = reader(BLANK, FINE, {"broken": False, "problems": ["The grey text is small."]},
               {"broken": True, "problems": ["a\x00  b\n", "a b", 5, "", *"cdefgh"]})
    assert await r.problems(png()) == ["The page is blank."]
    for _ in range(2):
        assert await r.problems(png()) == []
    assert await r.problems(png()) == ["a b", "c", "d", "e", "f"]
    user, options = r.model.asked[0]
    assert options["task_type"] == "oracle.page" and options["sensitive"] is True
    assert options["schema"] == vision.BROKEN_SCHEMA and options["picture"].startswith("data:image/png")


@pytest.mark.parametrize("said", [{"broken": "true", "problems": ["x"]}, {"broken": True, "problems": "all"},
                                  {"broken": True, "problems": []}, {"problems": ["x"]}])
async def test_an_answer_that_is_neither_is_no_finding_and_not_fine(said):
    with pytest.raises(vision.Unclear, match="did not say clearly"):
        await reader(said).problems(png())
    found = await Look({}, said).run(ONE)
    assert found.fine == found.drafts == [] and "did not say clearly" in found.errors[0]
    assert found.covered() == [("GGD", f"oracle answer <{ONE}>")]  # an open finding stays as it is


async def test_a_held_gpu_is_told_apart():
    with pytest.raises(vision.NoTurn):
        await reader(llm.GpuHeldError("gaming")).problems(png())
    with pytest.raises(vision.VisionError) as e:
        await reader(llm.ProviderError("vision timed out")).problems(png())
    assert not isinstance(e.value, vision.NoTurn)


# ── Looking at them all ───────────────────────────────────────────

class Look:
    """look() with made-up sites. sites: {url: its status, None for no answer, or a place it sends to}"""

    def __init__(self, sites, *answers):
        self.sites, self.reader, self.taken, self.slept, self.now = sites, reader(*answers), [], [], 0
        self.asked = []

    def handle(self, request):
        self.asked.append(str(request.url))
        found = self.sites.get(str(request.url), 200)
        found = found.pop(0) if isinstance(found, list) else found
        if found is None:
            raise httpx.ConnectError("no route")
        if isinstance(found, str):
            return httpx.Response(302, headers={"location": found})
        return httpx.Response(found, text="x" * 100)

    async def take(self, program, url):
        self.taken.append(url)
        self.now += 60
        return png()

    async def sleep(self, seconds):
        self.slept.append(seconds)

    async def run(self, *urls):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.handle)) as client:
            return await site_look.look([Page("GGD", url) for url in urls], "chrome", self.reader, client,
                                        take=self.take, sleep=self.sleep, clock=lambda: self.now)


async def test_only_a_page_that_looks_broken_twice_is_a_finding():
    look = Look({}, BLANK, FINE, BLANK, {"broken": True, "problems": ["Two pictures did not load."]})
    found = await look.run(ONE, TWO)
    assert [p.url for p in found.fine] == [ONE] and look.slept == [site_look.AGAIN_SECONDS] * 2
    (draft,) = found.drafts
    assert (draft.project_key, draft.severity, draft.ref) == ("GGD", "medium", f"oracle look <{TWO}>")
    assert draft.title == f"{TWO} looks broken: Two pictures did not load."
    assert "can be wrong" in draft.rationale and found.errors == []


async def test_what_the_server_answers_needs_no_picture():
    look = Look({ONE: 500, TWO: [404, 200], "https://three.example.com/": 403}, FINE, FINE)
    found = await look.run(ONE, TWO, "https://three.example.com/")
    (draft,) = found.drafts
    assert (draft.severity, draft.title) == ("high", f"{ONE} answers with an error (500)")
    # Found the second time; and a wall against programs is for the picture to judge
    assert [p.url for p in found.fine] == [TWO] and look.taken == [TWO, "https://three.example.com/"]


async def test_only_the_same_kind_of_trouble_counts_twice():
    """A doubtful picture and one failed answer are not a page that failed twice."""
    look = Look({ONE: [200, 502, 200]}, BLANK, FINE)
    found = await look.run(ONE)
    assert (found.drafts, len(found.fine), len(look.slept)) == ([], 1, 2)
    (draft,) = (await Look({ONE: [200, 502, 503]}, BLANK).run(ONE)).drafts
    assert draft.severity == "high" and draft.ref == f"oracle answer <{ONE}>"
    assert "First it answers with an error (502), then it" in draft.rationale
    (draft,) = (await Look({ONE: [502, 200, 200]}, BLANK, BLANK).run(ONE)).drafts
    assert (draft.severity, draft.ref) == ("medium", f"oracle look <{ONE}>")


async def test_a_silent_page_is_a_finding_only_when_the_internet_works():
    for sites in ({ONE: None}, {ONE: [200, None, None, None, None]}):  # it answered, then went down
        look = Look(sites, BLANK)
        found = await look.run(ONE)  # the only page there is
        assert [d.title for d in found.drafts] == [f"{ONE} does not answer"] and found.errors == []
    found = await Look({ONE: None, TWO: 500}).run(ONE, TWO)
    assert len(found.drafts) == 2 and found.errors == []
    for sites in ({ONE: None, TWO: None}, {ONE: None}):  # the Wi-Fi went on the way
        found = await Look({**sites, site_look.ELSEWHERE: None}, FINE).run(TWO, ONE)
        assert found.drafts == [] and "this PC may be offline" in found.errors[0]
    found = await Look({ONE: None, site_look.ELSEWHERE: "http://192.168.1.1/"}).run(ONE)  # a sign-in page of the Wi-Fi's
    assert found.drafts == [] and "this PC may be offline" in found.errors[0]
    # A name that is gone from DNS is a page that does not answer
    found = await Look({}).run("https://one.invalid/")
    assert [d.title for d in found.drafts] == ["https://one.invalid/ does not answer"]
    found = await Look({ONE: [None, None, 200]}, FINE).run(ONE, TWO)
    assert found.drafts == [] and "then did" in found.unsure[0]
    # It answers again, with an error: that is no recovery
    (draft,) = (await Look({ONE: [None, None, 503]}).run(ONE)).drafts
    assert draft.title == f"{ONE} answers with an error (503)"
    assert "First it does not answer, then it" in draft.rationale


async def test_what_a_wall_shows_is_no_finding():
    found = await Look({ONE: 403, TWO: 429}, BLANK, BLANK, FINE).run(ONE, TWO)
    assert found.drafts == found.fine == []
    for url, said in zip((ONE, TWO), found.unsure, strict=True):
        assert url in said and "turns programs away" in said
    # Nor does it quiet a finding from the day before, not even that the page was down
    assert found.covered() == []


async def test_only_the_last_look_says_the_server_is_back():
    found = await Look({ONE: [200, 500, "http://10.0.0.1/"]}, BLANK).run(ONE)
    assert "not on the internet" in found.errors[0] and found.covered() == []


async def test_many_silent_pages_are_asked_at_the_same_time():
    urls = [f"https://{n}.example.com/" for n in range(5)]
    look, now, most = Look(dict.fromkeys(urls)), 0, 0
    handle = look.handle

    async def slow(request):
        nonlocal now, most
        now, most = now + 1, max(most, now + 1)
        await asyncio.sleep(0.02)
        now -= 1
        return handle(request)
    look.handle = slow
    assert len((await look.run(*urls)).drafts) == 5 and most == 5


@pytest.mark.parametrize("onward", ["http://192.168.1.1/reboot", "http://localhost:8000/", "/loop",
                                    f"https://{HOME}/"])
async def test_a_page_that_leads_off_the_internet_is_not_followed(onward):
    look = Look({ONE: onward, "https://one.example.com/loop": "http://10.0.0.1/"})
    found = await look.run(ONE)
    assert look.taken == [] and "not on the internet" in found.errors[0]
    # Nothing at home was asked for anything
    assert all(url.startswith("https://one.example.com/") for url in look.asked)


async def test_other_redirects():
    assert (await Look({ONE: TWO}, FINE).run(ONE)).fine == [Page("GGD", ONE)]
    (draft,) = (await Look({ONE: ONE}).run(ONE)).drafts
    assert "round in a circle" in draft.title


async def test_an_address_that_cannot_be_used_stops_no_other_page():
    found = await Look({}, FINE).run("https://-\u00fc-.example.com", TWO)
    assert [p.url for p in found.fine] == [TWO] and found.errors == ["GGD: that address can't be opened"]


def test_each_day_starts_with_another_page():
    todo = [Page("GGD", f"https://example.com/{n}") for n in range(3)]
    firsts = {site_look.in_turn(todo, date(2027, 1, day))[0] for day in (1, 2, 3)}
    assert firsts == set(todo) and site_look.in_turn([], date(2027, 1, 1)) == []
    assert sorted(site_look.in_turn(todo, date(2027, 1, 2)), key=str) == todo
    # More than a day's worth: each still has its turn
    many = [Page("GGD", f"https://example.com/{n}") for n in range(site_look.MOST_PAGES + 5)]
    days = [site_look.in_turn(many, date(2027, 1, day)) for day in range(1, 29)]
    assert {len(day) for day in days} == {site_look.MOST_PAGES} and set(sum(days, [])) == set(many)


async def test_a_page_that_could_not_be_looked_at_is_said_once_and_keeps_its_finding():
    found = await Look({}, llm.ProviderError("vision timed out"), FINE,
                       llm.ProviderError("vision timed out")).run(ONE, TWO, "https://three.example.com/")
    assert found.errors == ["GGD: The picture could not be read: vision timed out"]
    # The server gave all three: a finding that one does not answer has stopped
    assert found.covered() == [("GGD", f"oracle look <{TWO}>"), *(
        ("GGD", f"oracle answer <{url}>") for url in (TWO, ONE, "https://three.example.com/"))]


async def test_a_hold_or_the_clock_leaves_the_rest_for_another_day(monkeypatch):
    found = await Look({}, FINE, llm.GpuHeldError("gaming")).run(ONE, TWO, "https://three.example.com/")
    assert (len(found.fine), found.left, found.errors) == (1, 2, [])
    monkeypatch.setattr(site_look, "RUN_SECONDS", 30)
    found = await Look({}, FINE).run(ONE, TWO)
    assert (len(found.fine), found.left) == (1, 1)


# ── The job ───────────────────────────────────────────────────────

async def project(client, key, live_url, stage="live"):
    res = await client.post("/api/projects", json={"name": key, "type": "saas", "key": key,
                                                   "live_url": live_url, "stage": stage})
    assert res.status_code == 201, res.text


async def test_which_pages(client):
    await project(client, "GGD", ONE)
    await project(client, "DCL", "http://localhost:3000")
    await project(client, "OLD", "https://old.example.com", stage="retired")
    await project(client, "BAT", "https://parked.example.com", stage="parked")
    await project(client, "PRX", "praxis.example.com")
    await project(client, "OUT", "https://out.example.com")
    out = next(p for p in (await client.get("/api/projects")).json() if p["key"] == "OUT")
    await client.delete(f"/api/projects/{out['id']}")
    settings = SimpleNamespace(site_look_pages=f"dcl={TWO}, GGD={ONE}, GGD=http://10.0.0.1,{ONE}, BAT={TWO}, NOPE={TWO},"
                                               f"OUT={TWO}")
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        found, wrong, left_out = await site_look.pages(db, settings)
    assert found == [Page("GGD", ONE), Page("PRX", "https://praxis.example.com"), Page("DCL", TWO)]
    assert left_out == ["DCL: its Live URL is not the address of a page on the internet",
                        "BAT: parked or retired, so its SITE_LOOK_PAGES are not opened",
                        "OUT: removed from APEX, so its SITE_LOOK_PAGES are not opened"]
    assert len(wrong) == 3 and all("KEY=https://example.com/page" in w for w in wrong[:2])
    assert wrong[2].endswith("no live project with the key NOPE")


@pytest.fixture
async def job(client, monkeypatch, fake_chrome):
    await project(client, "GGD", ONE)
    program = fake_chrome(f"open(shot, 'wb').write({png()!r})\n")
    monkeypatch.setattr(site_look, "get_settings", lambda: SimpleNamespace(
        look_browser=run.browser or program, site_look_pages=run.pages))
    monkeypatch.setattr(site_look, "AGAIN_SECONDS", 0)
    monkeypatch.setattr(site_look, "make_client", lambda proxy: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200))))

    async def run(*answers):
        r = reader(*answers)

        def make_reader(batch=False):
            assert batch is True  # nobody waits on it, and a hold stops it
            return r
        monkeypatch.setattr(vision, "make_reader", make_reader)
        return await site_look.run_job()
    run.browser, run.pages = "", ""
    return run


async def findings(client):
    res = await client.get("/api/findings", params={"include_closed": "true"})
    return res.json()


async def test_the_job_makes_one_finding_a_page_and_quiets_it(client, job, db):
    assert await job(BLANK, BLANK) is None
    (finding,) = await findings(client)
    assert finding["title"] == f"{ONE} looks broken: The page is blank."
    assert (finding["severity"], finding["status"]) == ("medium", "new")
    event = await db.fetchrow("select module, payload::text p from events where kind = 'finding.created'")
    assert event["module"] == "oracle" and "blank" not in event["p"]
    await job(BLANK, {"broken": True, "problems": ["It says error 1020."]})
    (finding,) = await findings(client)
    assert finding["title"].endswith("It says error 1020.")
    await job(FINE)
    (finding,) = await findings(client)
    assert finding["severity"] == "low" and finding["rationale"].startswith("No longer seen at the last look")


async def test_a_page_not_looked_at_any_more_keeps_no_open_finding(client, job):
    await job(BLANK, BLANK)
    (project,) = (await client.get("/api/projects")).json()
    res = await client.patch(f"/api/projects/{project['id']}", json={"live_url": TWO})
    assert res.status_code == 200, res.text
    await job(BLANK, BLANK)
    old, new = sorted(await findings(client), key=lambda f: ONE not in f["title"])
    assert (old["severity"], new["severity"]) == ("low", "medium") and TWO in new["title"]


async def test_a_page_broken_again_after_done_comes_back(client, job, db):
    await job(BLANK, BLANK)
    (finding,) = await findings(client)
    await client.patch(f"/api/findings/{finding['id']}", json={"status": "done"})
    await job(BLANK, BLANK)  # the same day: he may just have fixed it
    assert (await findings(client))[0]["status"] == "done"
    await db.execute("update recommendations set reviewed_at = now() - interval '3 days', "
                     "updated_at = now() - interval '3 days'")
    await job(BLANK, BLANK)
    (finding,) = await findings(client)
    assert finding["status"] == "new" and "came back" in finding["rationale"]


async def test_a_rejected_false_alarm_hides_no_outage(client, job, monkeypatch):
    await job(BLANK, BLANK)
    (finding,) = await findings(client)
    await client.patch(f"/api/findings/{finding['id']}", json={"status": "rejected"})
    monkeypatch.setattr(site_look, "make_client", lambda proxy: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(500))))
    await job()
    assert sorted((f["status"], f["severity"]) for f in await findings(client)) == [
        ("new", "high"), ("rejected", "medium")]


async def test_the_job_is_off_until_it_has_a_browser(client, job):
    from src.config import Settings
    assert Settings.model_fields["look_browser"].default == ""
    job.browser = " "
    assert await job() == "skipped"
    job.browser = "/nowhere/chrome"
    with pytest.raises(site_look.SiteLookError, match="names no program"):
        await job()


async def test_the_job_saves_what_it_could_and_says_what_it_could_not(client, job):
    job.pages = f"NOPE={TWO}, GGD=nothing"
    with pytest.raises(site_look.SiteLookError) as e:
        await job(*[BLANK] * 4)  # which page is first changes by the day
    assert "no live project with the key NOPE" in str(e.value) and "GGD has no address" in str(e.value)
    assert len(await findings(client)) == 1


async def test_a_run_the_gpu_kept_from_looking_is_no_look(client, job):
    assert await job(llm.GpuHeldError("gaming")) == "skipped"


def test_the_job_is_listed():
    from src.scheduler.jobs import JOBS
    (spec,) = [j for j in JOBS if j.id == "site-look"]
    # The last page may take its three looks after the clock ran out
    worst = 3 * (browser.TIMEOUT_SECONDS + site_look.ANSWER_SECONDS + vision.GPU_WAIT_SECONDS
                 + vision.OLLAMA_TIMEOUT + llm.MODELS["vision"].deadline) + 2 * site_look.AGAIN_SECONDS
    # Then whether the internet works, and the silent ones once more, all at once
    worst += 2 * site_look.ANSWER_SECONDS
    assert spec.module == "oracle" and spec.timeout_seconds > site_look.RUN_SECONDS + worst


async def test_by_hand(monkeypatch, capsys, tmp_path, fake_chrome):
    program = fake_chrome(f"open(shot, 'wb').write({png()!r})\n")
    monkeypatch.setattr(site_look, "get_settings",
                        lambda: SimpleNamespace(look_browser=program, site_look_pages=""))
    monkeypatch.setattr(vision, "make_reader", lambda batch=False: reader(BLANK))
    kept = tmp_path / "kept.png"
    monkeypatch.setattr(site_look, "make_client", lambda proxy: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200))))
    args = SimpleNamespace(page=ONE, keep=str(kept))
    assert await site_look._main(args) == 0
    assert "The page is blank." in capsys.readouterr().out and kept.read_bytes() == png()
    assert await site_look._main(SimpleNamespace(page="http://127.0.0.1", keep=None)) == 1
