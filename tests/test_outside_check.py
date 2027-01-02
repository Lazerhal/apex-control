"""The outside check: the PC's signal and the setup, with a made-up check, Telegram, Wrangler and
sudo. What the check itself decides is tested in infra/outside-check/check.test.mjs, run here too."""
import configparser
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from src import outside_check, supervisor
from src.config import get_settings
from src.machine import morpheus
from src.outside_check import CheckFailed, SetupStopped
from tests.conftest import TELEGRAM_TOKEN
from tests.test_austin_projects import bot  # noqa: F401 (the fixtures below need it)
from tests.test_machine_power import agent, approve_and_confirm, carry_out, file  # noqa: F401
from tests.test_morpheus_api import told  # noqa: F401 (a fixture)

FOLDER = Path("infra/outside-check")
HOUR = 3600
NEW_TOKEN = "987654321:" + "b" * 35


class Check:
    """The check on Cloudflare: notes each request and answers as told."""

    def __init__(self):
        self.got, self.status, self.answer, self.location = [], 200, {"trouble": []}, None
        check = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                check.got.append((self.path, self.headers["authorization"], body))
                self.send_response(check.status)
                if check.location:
                    self.send_header("location", check.location)
                self.end_headers()
                self.wfile.write(json.dumps(check.answer).encode())

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def check():
    made = Check()
    yield made
    made.server.shutdown()
    made.server.server_close()


@pytest.fixture
def austin(monkeypatch):
    """What Austin sent, and whether Telegram takes it."""
    class Austin:
        sent, works = [], True
    Austin.sent = []

    async def send(token, chat_id, text):
        assert token == TELEGRAM_TOKEN
        if Austin.works:
            Austin.sent.append(text)
        return Austin.works
    monkeypatch.setattr(supervisor, "send", send)
    return Austin


@pytest.fixture
def pc(tmp_path, monkeypatch, check, austin):
    """A PC where the check is set up and the supervisor has just run."""
    for name in ("CONFIG", "STATE", "SUPERVISOR_STATE"):
        monkeypatch.setattr(outside_check, name, tmp_path / "home" / f"{name.lower()}.json")
    outside_check._save(outside_check.CONFIG, {"url": check.url, "key": "the-key"})
    outside_check.SUPERVISOR_STATE.write_text("{}")
    return tmp_path


def test_what_the_check_decides():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    result = subprocess.run([node, "--test", str(FOLDER / "check.test.mjs")], capture_output=True,
                            text=True, timeout=120)
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-2000:]


# ── The signal ────────────────────────────────────────────────────

def test_the_signal_says_which_boot_and_whether_the_supervisor_runs(pc, check, capsys):
    assert outside_check.main(["signal"]) == 0
    assert check.got == [("/signal", "Bearer the-key",
                          {"boot": outside_check.boot_id(), "supervisor_late": False})]
    assert "the check works" in capsys.readouterr().out


def test_the_supervisor_is_late_from_50_minutes_but_not_right_after_a_boot(pc):
    now = time.time()
    os.utime(outside_check.SUPERVISOR_STATE, (now - 49 * 60, now - 49 * 60))
    assert outside_check.supervisor_late(now, up=5 * HOUR) is False
    os.utime(outside_check.SUPERVISOR_STATE, (now - 51 * 60, now - 51 * 60))
    assert outside_check.supervisor_late(now, up=5 * HOUR) is True
    assert outside_check.supervisor_late(now, up=10 * 60) is None  # the PC was off meanwhile
    outside_check.SUPERVISOR_STATE.unlink()
    assert outside_check.supervisor_late(now, up=5 * HOUR) is True
    assert outside_check.supervisor_late(now, up=10 * 60) is None


def test_the_signal_reads_the_file_the_supervisor_saves():
    source = Path("src/outside_check.py").read_text()
    assert f'SUPERVISOR_STATE = Path.home() / "{supervisor.STATE_FILE.relative_to(Path.home())}"' in source


def test_without_a_setup_nothing_is_sent(pc, check, capsys):
    outside_check.CONFIG.unlink()
    assert outside_check.main(["signal"]) == 0
    assert outside_check.main(["test"]) == 1
    outside_check.planned_shutdown(60)
    assert check.got == []
    assert not outside_check.STATE.exists()


@pytest.mark.parametrize("content", ["", "[]", '{"url": "https://x.example"}', '{"url": 5, "key": "k"}',
                                     '{"url": "http://x.example", "key": "k"}', '{"url": "https://x", "key": ""}',
                                     '{"url": "https://[x.example", "key": "k"}'])
def test_a_broken_config_is_a_failed_signal_and_shows_no_key(pc, check, content, caplog, capsys, austin):
    outside_check.CONFIG.write_text(content)
    assert outside_check.main(["signal"]) == 1  # so systemd shows it as failed
    assert outside_check.main(["test"]) == 1
    outside_check.planned_shutdown(60)
    assert check.got == [] and austin.sent == []
    assert "Run its setup again" in caplog.text and "Run its setup again" in capsys.readouterr().out
    assert "x.example" not in caplog.text


def test_austin_tells_of_a_broken_config(pc, austin):
    outside_check.CONFIG.write_text("{")
    assert outside_check.main(["signal"]) == 1
    state = json.loads(outside_check.STATE.read_text())
    outside_check.STATE.write_text(json.dumps({**state, "since": {"config": time.time() - HOUR}}))
    assert outside_check.main(["signal"]) == 1
    assert len(austin.sent) == 1 and "sends no signal" in austin.sent[0]


def test_the_signal_needs_nothing_but_python():
    """A broken .env or package must not look like a PC that is off."""
    code = ("import sys; import src.outside_check as o; "
            "print([m for m in sys.modules if m.split('.')[0] in ('httpx', 'pydantic', 'asyncpg', 'sqlalchemy')"
            " or m == 'src.config'])")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert result.stdout.strip() == "[]", result.stderr


def test_the_key_never_follows_a_redirect_or_shows_in_an_error(pc, check, caplog):
    other = Check()
    check.status, check.location = 302, other.url + "/signal"
    assert outside_check.main(["signal"]) == 1
    assert other.got == []
    other.server.shutdown()
    other.server.server_close()
    assert "the-key" not in caplog.text and check.url not in caplog.text


@pytest.mark.parametrize("status,code", [(401, "refused"), (404, "refused"), (429, "unreachable"),
                                         (500, "unreachable"), (503, "unreachable")])
def test_what_an_error_means(pc, check, status, code):
    check.status = status
    with pytest.raises(CheckFailed) as e:
        outside_check.post(outside_check.read_config(), "/signal", {})
    assert e.value.code == code


def test_nobody_there_or_nonsense_is_unreachable(pc, check):
    for answer in (["not", "the", "check"], {}, {"trouble": None}, {"trouble": "schedule"}):
        check.answer = answer
        with pytest.raises(CheckFailed, match="not the check"):
            outside_check.post(outside_check.read_config(), "/signal", {})
    with pytest.raises(CheckFailed) as e:
        outside_check.post({"url": "http://127.0.0.1:1", "key": "k"}, "/signal", {})
    assert e.value.code == "unreachable"


# ── Who checks the check ──────────────────────────────────────────

def test_austin_tells_of_a_trouble_that_lasts_an_hour_and_when_it_is_over(pc, austin):
    now = time.time()
    for i in range(12):
        outside_check.follow(["schedule"], now + i * 300)
    assert austin.sent == []
    outside_check.follow(["schedule"], now + HOUR)
    outside_check.follow(["schedule"], now + HOUR + 300)
    assert len(austin.sent) == 1 and "has stopped looking" in austin.sent[0]
    outside_check.follow([], now + 2 * HOUR)
    assert len(austin.sent) == 2 and austin.sent[1].startswith("✅ Over now:")
    outside_check.follow([], now + 3 * HOUR)
    assert len(austin.sent) == 2


def test_hours_with_the_pc_off_are_not_hours_of_trouble(pc, austin):
    now = time.time()
    outside_check.follow(["unreachable"], now)  # the network goes down first
    outside_check.follow(["unreachable"], now + 8 * HOUR)  # and isn't up yet at the boot
    assert austin.sent == []
    outside_check.follow(["token"], now + 9 * HOUR)
    for i in range(13):
        outside_check.follow(["token"], now + 9 * HOUR + i * 300)
    outside_check.follow(["token"], now + 17 * HOUR)  # told already: a night off doesn't tell it anew
    assert len(austin.sent) == 1


def test_a_trouble_that_comes_and_goes_is_not_told(pc, austin):
    now = time.time()
    for i in range(30):
        outside_check.follow(["unreachable"] if i % 2 else [], now + i * 300)
    assert austin.sent == []


def test_an_internet_outage_is_not_told_as_the_checks_fault(pc, austin):
    now = time.time()
    austin.works = False
    for i in range(30):
        outside_check.follow(["unreachable"], now + i * 300)
    austin.works = True
    outside_check.follow([], now + 30 * 300)
    assert austin.sent == []


def test_what_cant_be_seen_is_not_over(pc, austin):
    now = time.time()
    for i in range(13):
        outside_check.follow(["token"], now + i * 300)
    outside_check.follow(["unreachable"], now + HOUR + 300)
    assert len(austin.sent) == 1
    outside_check.follow(["token"], now + HOUR + 600)
    outside_check.follow([], now + HOUR + 900)
    assert len(austin.sent) == 2


def test_a_trouble_seen_once_doesnt_grow_old_while_the_check_is_away(pc, austin):
    now = time.time()
    outside_check.follow(["telegram"], now)
    for i in range(1, 15):
        outside_check.follow(["unreachable"], now + i * 300)
    assert len(austin.sent) == 1
    assert "doesn't answer" in austin.sent[0] and "can't reach Telegram" not in austin.sent[0]


def test_an_unknown_trouble_or_a_broken_state_is_no_crash(pc, check, austin):
    check.answer = {"trouble": ["something-new", 5, ["token"], {"token": 1}, None]}
    outside_check.STATE.write_text('{"since": 5}')
    assert outside_check.main(["signal"]) == 0
    assert austin.sent == []


def test_every_trouble_the_check_can_name_has_words():
    script = (FOLDER / "watch.mjs").read_text() + (FOLDER / "worker.mjs").read_text()
    named = set(re.findall(r'found\.push\("(\w+)"\)|return "(token|telegram)"|\? "(chat)"', script))
    assert {word for words in named for word in words if word} == set(outside_check.TROUBLE) - set(outside_check.BLIND)


# ── A shutdown Hunter asked for ───────────────────────────────────

async def test_a_shutdown_is_announced_before_the_pc_goes_down(pc, check, client, agent, told):  # noqa: F811
    req = await file(client)
    await approve_and_confirm(client, req["key"])
    await carry_out()
    assert [(path, body["shutdown_in"]) for path, _, body in check.got] == [("/signal", 60)]


async def test_a_restart_or_a_failed_shutdown_is_not(pc, check, client, agent, told):  # noqa: F811
    req = await file(client, "reboot")
    await approve_and_confirm(client, req["key"])
    await carry_out()
    agent.failed = "shutdown"
    req = await file(client)
    await approve_and_confirm(client, req["key"])
    await carry_out()
    assert check.got == []


async def test_a_shutdown_that_may_be_on_its_way_is_announced_too(pc, check, client, agent, told):  # noqa: F811
    for answer, announced in (("not_added", 0), ("unsure", 1)):
        setattr(agent, answer, "shutdown")
        req = await file(client)
        await approve_and_confirm(client, req["key"])
        await carry_out()
        assert len(check.got) == announced
        agent.not_added = None


@pytest.mark.parametrize("error, announced", [
    (httpx.ReadTimeout, 1), (httpx.ReadError, 1), (httpx.RemoteProtocolError, 1),
    (httpx.ConnectError, 0), (httpx.ConnectTimeout, 0), (httpx.PoolTimeout, 0)])
async def test_a_shutdown_whose_answer_never_came_is_announced(
        pc, check, client, agent, told, monkeypatch, error, announced):  # noqa: F811
    req = await file(client)
    await approve_and_confirm(client, req["key"])
    answer = type(agent).__call__

    def lost(self, request):
        if request.url.path == "/actions":
            raise error("lost", request=request)
        return answer(self, request)
    monkeypatch.setattr(type(agent), "__call__", lost)
    assert (await carry_out())["waiting"] == 1  # asked again in the next round
    notices = [body["shutdown_in"] for _, _, body in check.got]
    assert notices == [outside_check.LONGEST_NOTICE] * announced


async def test_a_shutdowns_lost_answer_leaves_time_to_announce_it(pc, check, client, agent, told):  # noqa: F811
    waits = {}
    answer = type(agent).__call__

    def noting(self, request):
        if request.url.path == "/actions":
            action = json.loads(request.content)["action"]
            waits[action] = request.extensions["timeout"]["read"]
        return answer(self, request)
    agent.transport = lambda: httpx.MockTransport(lambda request: noting(agent, request))
    for action in ("shutdown", "reboot"):
        req = await file(client, action)
        await approve_and_confirm(client, req["key"])
        assert (await carry_out())["ok"] == 1
    from windows.morpheus_agent.actions import COMMAND_SECONDS
    from windows.morpheus_agent.server import LOCK_WAIT
    assert COMMAND_SECONDS + LOCK_WAIT < waits["shutdown"] - 10
    assert waits["shutdown"] + outside_check.SHUTDOWN_TIMEOUT < 60  # the agent's shortest notice
    assert waits["reboot"] == morpheus.TIMEOUT.read


async def test_a_lookup_that_hangs_doesnt_hold_up_the_shutdown(pc, monkeypatch, caplog):
    released = threading.Event()
    monkeypatch.setattr(outside_check, "planned_shutdown", lambda seconds: released.wait(20))
    monkeypatch.setattr(outside_check, "SHUTDOWN_TIMEOUT", 0.05)
    began = time.monotonic()
    await outside_check.announce_shutdown(60)
    released.set()
    assert time.monotonic() - began < 5 and "in time" in caplog.text


@pytest.mark.parametrize("answer", [b"what?\r\n\r\n", b"HTTP/1.1 200 OK\r\nContent-Length: 90\r\n\r\n{"])
def test_a_garbled_answer_is_unreachable(pc, answer):
    with socket.create_server(("127.0.0.1", 0)) as listening:
        def serve():
            connection, _ = listening.accept()
            with connection:
                connection.recv(10_000)
                connection.sendall(answer)
        threading.Thread(target=serve, daemon=True).start()
        with pytest.raises(CheckFailed) as e:
            outside_check.post({"url": f"http://127.0.0.1:{listening.getsockname()[1]}", "key": "k"}, "/signal", {})
    assert e.value.code == "unreachable"


def test_the_shutdown_never_waits_for_the_check_or_fails_with_it(pc, check, monkeypatch, caplog):
    outside_check.planned_shutdown("soon")  # no number: the longest notice there is
    assert check.got[0][2]["shutdown_in"] == outside_check.LONGEST_NOTICE
    check.status = 500
    outside_check.planned_shutdown(60)
    monkeypatch.setattr(outside_check, "boot_id", lambda: 1 / 0)
    outside_check.planned_shutdown(60)
    assert caplog.text.count("wasn't told of the shutdown") == 2
    assert outside_check.SHUTDOWN_TIMEOUT <= 10


# ── The setup ─────────────────────────────────────────────────────

WRANGLER = """#!{python}
import json, os, sys
log = open({log!r}, "a")
args = sys.argv[1:]
secrets = sys.stdin.read() if args[:2] == ["secret", "bulk"] else None
print(json.dumps({{"args": args, "home": os.environ["HOME"], "secrets": secrets,
                   "cloudflare": [n for n in os.environ if n.startswith("CLOUDFLARE_")]}}), file=log)
if args[0] in {fails!r}:
    sys.exit(1)
if args[0] == "deploy":
    with open(os.environ["WRANGLER_OUTPUT_FILE_PATH"], "a") as out:
        print(json.dumps({{"type": "wrangler-session", "version": 1}}), file=out)
        print(json.dumps({{"type": "deploy", "targets": ["https://apex-outside-check.someone.workers.dev",
                                                         "schedule: */5 * * * *"]}}), file=out)
"""


@pytest.fixture
def workshop(pc, check, tmp_path, monkeypatch):
    """Everything the setup calls: npm, Wrangler and sudo that only note it, Telegram, a keyboard."""
    class Workshop:
        log, sudo_log = tmp_path / "wrangler.log", tmp_path / "sudo.log"
        typed, entered, started, statuses = [NEW_TOKEN], [], True, {}

        def wrangler(self, fails=()):
            path = tmp_path / "folder/node_modules/.bin/wrangler"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(WRANGLER.format(python=sys.executable, log=str(self.log), fails=list(fails)))
            path.chmod(0o755)

        def calls(self):
            return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
    shop = Workshop()
    shop.wrangler()
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    for name, script in {"npm": "#!/bin/sh\nexit 0\n", "node": "#!/bin/sh\necho v22.20.0\n",
                         "sudo": f'#!/bin/sh\necho "$@" >> {shop.sudo_log}\n'}.items():
        (bin_folder / name).write_text(script)
        (bin_folder / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_folder}:{os.environ['PATH']}")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "another-project's")
    monkeypatch.setattr(outside_check, "FOLDER", tmp_path / "folder")
    monkeypatch.setattr(outside_check.getpass, "getpass", lambda prompt: shop.typed.pop(0))

    def telegram(token, method, **body):
        assert token == NEW_TOKEN
        if method == "getMe":
            return shop.statuses.get("getMe", 200), {"username": "apex_watch_bot"}
        return shop.statuses.get(method, 200 if shop.started else 403), {}

    def press_start(prompt):
        shop.entered.append(prompt)
        shop.started = True
        return ""
    monkeypatch.setattr(outside_check, "telegram", telegram)
    monkeypatch.setattr("builtins.input", press_start)
    real = outside_check.post
    # The made-up address answers here
    monkeypatch.setattr(outside_check, "post", lambda config, *args: real({**config, "url": check.url}, *args))
    monkeypatch.setattr(outside_check.time, "sleep", lambda seconds: None)
    return shop


def test_the_first_setup(workshop, pc, check, capfd):
    outside_check.CONFIG.unlink()
    workshop.started = False
    assert outside_check.main(["setup"]) == 0
    calls = workshop.calls()
    assert [call["args"][0] for call in calls] == ["login", "deploy", "secret", "logout"]
    assert calls[0]["args"][1:] == ["--scopes", *outside_check.SCOPES]
    # A home of its own, gone afterwards, and no other project's Cloudflare token
    homes = {call["home"] for call in calls}
    assert len(homes) == 1 and not Path(homes.pop()).exists()
    assert all(call["cloudflare"] == [] for call in calls)
    config = json.loads(outside_check.CONFIG.read_text())
    assert config["url"] == "https://apex-outside-check.someone.workers.dev"
    assert re.fullmatch(r"[0-9a-f]{64}", config["key"])
    assert stat.S_IMODE(outside_check.CONFIG.stat().st_mode) == 0o600
    assert json.loads(calls[2]["secrets"]) == {"BOT_TOKEN": NEW_TOKEN, "SIGNAL_KEY": config["key"],
                                               "CHAT_ID": str(get_settings().telegram_owner_chat_id)}
    assert [path for path, _, _ in check.got] == ["/test", "/signal"]
    assert workshop.entered and "t.me/apex_watch_bot" in workshop.entered[0]
    sudo = workshop.sudo_log.read_text().splitlines()
    assert sudo[0].startswith("install -m 644") and sudo[-1] == "systemctl enable --now apex-signal.timer"
    shown = "".join(capfd.readouterr())
    assert NEW_TOKEN not in shown and config["key"] not in shown
    assert NEW_TOKEN not in json.dumps([call["args"] for call in calls])


def test_a_second_setup_keeps_the_token_and_the_key(workshop, pc):
    workshop.typed = [""]
    assert outside_check.main(["setup", "--device"]) == 0
    assert [call["args"][0] for call in workshop.calls()] == ["login", "deploy", "secret", "logout"]
    # A changed chat in .env reaches the check too
    assert json.loads(workshop.calls()[2]["secrets"]) == {
        "CHAT_ID": str(get_settings().telegram_owner_chat_id), "SIGNAL_KEY": "the-key"}
    assert "--device" in workshop.calls()[0]["args"]
    assert json.loads(outside_check.CONFIG.read_text())["key"] == "the-key"


def test_a_setup_over_a_broken_config_starts_anew(workshop, pc):
    outside_check.CONFIG.write_text("{")
    workshop.typed = ["", NEW_TOKEN]  # Enter keeps nothing: nobody knows what was there
    assert outside_check.main(["setup"]) == 0
    key = json.loads(outside_check.CONFIG.read_text())["key"]
    assert len(key) == 64 and json.loads(workshop.calls()[2]["secrets"])["SIGNAL_KEY"] == key


def test_austins_token_and_nonsense_are_turned_down(workshop, pc, capsys, monkeypatch):
    austins = "123456789:" + "a" * 35
    monkeypatch.setattr("src.config.get_settings", lambda: SimpleNamespace(
        telegram_bot_token=austins, telegram_owner_chat_id="42"))
    workshop.typed = ["hello", "", austins, NEW_TOKEN]
    outside_check.CONFIG.unlink()
    assert outside_check.main(["setup"]) == 0
    shown = capsys.readouterr().out
    assert "That is Austin's token" in shown and austins not in shown
    assert austins not in workshop.log.read_text()


@pytest.mark.parametrize("status,says", [(0, "can't be reached"), (429, "answered 429"), (500, "answered 500")])
def test_only_a_bot_that_wasnt_started_asks_for_start(workshop, pc, status, says, capsys):
    workshop.statuses["sendChatAction"] = status
    assert outside_check.main(["setup"]) == 1
    assert says in capsys.readouterr().out
    assert workshop.entered == [] and workshop.calls() == []


@pytest.mark.parametrize("fails", ["login", "deploy", "secret"])
def test_a_setup_that_stops_signs_out_and_changes_nothing_here(workshop, pc, fails, capsys):
    workshop.wrangler([fails])
    before = outside_check.CONFIG.read_text()
    assert outside_check.main(["setup"]) == 1
    assert "Stopped: " in capsys.readouterr().out
    assert workshop.calls()[-1]["args"] == ["logout"]
    assert outside_check.CONFIG.read_text() == before
    assert not workshop.sudo_log.exists()


def test_a_test_message_that_never_comes_stops_the_setup(workshop, pc, check, monkeypatch, capsys):
    check.status = 404
    monkeypatch.setattr(outside_check, "NEW_ADDRESS_WAIT", 0)
    outside_check.CONFIG.unlink()
    assert outside_check.main(["setup"]) == 1
    assert "refuses the key" in capsys.readouterr().out
    assert not outside_check.CONFIG.exists() and not workshop.sudo_log.exists()


def test_a_new_address_that_fails_for_a_moment_is_tried_again(workshop, pc, check, monkeypatch, capsys):
    real, failures = outside_check.post, {"/test": 2, "/signal": 3}

    def post(config, path, *args):
        if failures[path]:
            failures[path] -= 1
            raise CheckFailed("unreachable", "gaierror")
        return real(config, path, *args)
    monkeypatch.setattr(outside_check, "post", post)
    assert outside_check.main(["setup"]) == 0
    assert [path for path, _, _ in check.got] == ["/test", "/signal"]
    assert "Done." in capsys.readouterr().out


def test_the_setup_shows_what_the_check_says_of_itself(workshop, pc, check, monkeypatch, caplog):
    real = outside_check.post
    monkeypatch.setattr(outside_check, "post", lambda config, path, *args: (
        {"trouble": ["schedule"]} if path == "/signal" else real(config, path, *args)))
    assert outside_check.main(["setup"]) == 0
    assert "has stopped looking" in caplog.text


def test_a_first_signal_that_never_comes_leaves_the_rest_to_the_timer(workshop, pc, check, monkeypatch, capsys):
    real = outside_check.post

    def post(config, path, *args):
        if path == "/signal":
            raise CheckFailed("unreachable", "gaierror")
        return real(config, path, *args)
    monkeypatch.setattr(outside_check, "post", post)
    monkeypatch.setattr(outside_check, "NEW_ADDRESS_WAIT", 0)
    assert outside_check.main(["setup"]) == 1
    shown = capsys.readouterr().out
    assert "Everything is set up" in shown and "(gaierror)" in shown and "don't run the setup again" in shown
    assert "Stopped" not in shown and "Done." not in shown
    assert workshop.sudo_log.read_text().splitlines()[-1] == "systemctl enable --now apex-signal.timer"


@pytest.mark.parametrize("error, kind", [
    (urllib.error.URLError(socket.gaierror(-2, "x.example not known")), "gaierror"),
    (urllib.error.URLError("no host given: x.example"), "URLError"), (TimeoutError("x.example"), "TimeoutError")])
def test_an_error_says_what_kind_it_was_and_not_where(pc, monkeypatch, error, kind):
    def fail(*args, **kw):
        raise error
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: SimpleNamespace(open=fail))
    with pytest.raises(CheckFailed) as e:
        outside_check.post({"url": "https://x.example", "key": "k"}, "/signal", {})
    assert (e.value.code, str(e.value)) == ("unreachable", kind)


def test_the_address_must_be_the_checks_own(tmp_path):
    output = tmp_path / "out"
    for targets in ([], ["schedule: */5 * * * *"], ["https://evil.example"], ["http://x.workers.dev"]):
        output.write_text(json.dumps({"type": "deploy", "targets": targets}) + "\n")
        with pytest.raises(SetupStopped):
            outside_check.deployed_address(output)
    output.write_text(json.dumps({"type": "deploy", "targets": ["a.b.workers.dev"]}))
    assert outside_check.deployed_address(output) == "https://a.b.workers.dev"
    with pytest.raises(SetupStopped):
        outside_check.deployed_address(tmp_path / "missing")


def test_an_old_node_is_not_enough(tmp_path, monkeypatch):
    (tmp_path / "node").write_text("#!/bin/sh\necho v20.20.2\n")
    (tmp_path / "node").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    with pytest.raises(SetupStopped, match="nvm install 22"):
        outside_check.find_node()
    newer = tmp_path / ".nvm/versions/node/v24.1.0/bin/node"
    newer.parent.mkdir(parents=True)
    newer.write_text("#!/bin/sh\necho v24.1.0\n")
    newer.chmod(0o755)
    with pytest.raises(SetupStopped):  # without its npm it is no use
        outside_check.find_node()
    (newer.parent / "npm").touch()
    assert outside_check.find_node() == newer


# ── The files ─────────────────────────────────────────────────────

def units(name):
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str
    parser.read_string((FOLDER / name).read_text())
    return parser


def test_the_units_send_a_signal_every_five_minutes():
    service, timer = units("apex-signal.service"), units("apex-signal.timer")
    assert service["Service"]["ExecStart"].endswith("/.venv/bin/python -m src.outside_check signal")
    assert service["Service"]["Type"] == "oneshot"
    assert timer["Timer"]["OnUnitActiveSec"] == "5min"
    # Without it, enabling the timer on a PC that is already on would never send a first signal
    assert timer["Timer"]["OnBootSec"] == "1min"
    assert set(outside_check.UNITS) == {path.name for path in FOLDER.glob("apex-signal.*")}


def test_the_public_files_hold_no_address_key_or_token():
    config = re.sub(r"^\s*//.*$", "", (FOLDER / "wrangler.jsonc").read_text(), flags=re.MULTILINE)
    config = json.loads(config)
    assert set(config["vars"]) == {"PUBLIC_PAGE", "PUBLIC_PAGE_SAYS", "TIME_ZONE", "QUIET_FROM", "QUIET_UNTIL"}
    assert config["vars"]["PUBLIC_PAGE_SAYS"] in Path("infra/site/public/index.html").read_text()
    assert config["triggers"]["crons"] == ["*/5 * * * *"]  # one of the free plan's five
    assert config["workers_dev"] is True and config["preview_urls"] is False
    for path in FOLDER.iterdir():
        if path.is_file() and path.name not in ("package-lock.json", "check.test.mjs"):
            text = path.read_text()
            assert not outside_check.TOKEN.search(text), path
            assert not re.search(r"[\w-]+\.[\w-]+\.workers\.dev|account_id|[0-9a-f]{32}", text), path


def test_wrangler_is_pinned_with_everything_it_needs():
    package = json.loads((FOLDER / "package.json").read_text())
    lock = json.loads((FOLDER / "package-lock.json").read_text())
    assert re.fullmatch(r"[\d.]+", package["dependencies"]["wrangler"])
    assert lock["packages"]["node_modules/wrangler"]["version"] == package["dependencies"]["wrangler"]
    assert all("integrity" in entry for name, entry in lock["packages"].items() if name)
