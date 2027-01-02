"""The agent's door for APEX Core: a small HTTP server on 127.0.0.1 (listen_host, listen_port).

    GET  /health    the agent's version, what it may do (actions.choices) and when Windows
                    booted (power.booted_at: how APEX tells a Windows reboot after its UPS
                    shutdown from WSL or this agent restarting alone)
    GET  /fans      the curves of the Fan Control configs in the settings (fan_control.py), read
                    only: how APEX says what to change in them
    POST /actions   {"action": "power_plan", "value": "balanced", "request": "A-12"}

Every request needs the key in X-Morpheus-Key and must come from an allowed address
(allowed_clients). Every action asked for is written to the actions log, done, refused, failed,
unsure (it may or may not have happened) or not_added (Windows already had a shutdown on its
way), with who asked and the APEX approval it came with; the key never is. One action runs at
a time. Shutdown and reboot run only with an APEX approval (A-n), so a repeat is always known.
"""
import hmac
import ipaddress
import json
import logging
import os
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import VERSION, power
from .actions import ALLOWED, POWER, Failed, NotAdded, Refused, Runner, Unsure, check, choices
from .config import Config

MAX_BODY = 4096
# The longest the agent waits on one read from a caller (a stalled client is cut off)
READ_SECONDS = 10
# How long a request waits for the action before it. Then it gets 503, and APEX tries again
LOCK_WAIT = 5
# How long the agent remembers an approval it started or did, so a repeat is never run twice
KEEP_SECONDS = 3600
# An APEX approval's reference, as APEX sends it with an action (approval_rules.key)
APPROVAL = re.compile(r"A-[1-9][0-9]{0,9}")
audit = logging.getLogger("morpheus.actions")
logger = logging.getLogger("morpheus")


def _clean(value, limit: int = 80) -> str:
    """A value fit for one log line: no line breaks, cut short."""
    text = json.dumps(value) if not isinstance(value, str) else value
    return "".join(c if c.isprintable() else "?" for c in text)[:limit]


def allowed_client(address: str, allowed: tuple[str, ...]) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return any(ip in ipaddress.ip_network(net, strict=False) for net in allowed)


class NotRecorded(Exception):
    """done.json can't be read or written: no action runs, since one could then run twice."""


class Done:
    """The approvals the agent started or finished in the last KEEP_SECONDS, kept in a file
    (done.json in log_dir) so a restart remembers them too. APEX asks again only within 30
    minutes of an approval, so an hour covers every repeat, and nothing is dropped sooner.

    An action runs only once its "started" record is saved. If the file can't be read at
    start, or can't be written, every action is refused (503, so APEX tries again later) until
    it can: the agent never runs an approval it might have run already."""

    def __init__(self, path: Path, clock=time.time):
        self.path, self.clock = path, clock
        self.items: dict[str, dict] = {}
        self.broken: str | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass  # the first write says so
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(loaded, dict):
                    raise ValueError("not an object")
                self.items = {k: v for k, v in loaded.items() if isinstance(v, dict)
                              and v.get("state") in ("started", "done", "failed", "not_added")
                              and isinstance(v.get("at"), (int, float))}
            except (OSError, ValueError, UnicodeDecodeError) as e:
                # Read once, at start: a fixed file takes effect when the service restarts
                self.broken = (f"{path} can't be read ({type(e).__name__}); no action runs until "
                               "it is fixed or deleted and the ApexMorpheus service restarted")
                logger.error(self.broken)
        self._drop_old()

    def _drop_old(self) -> None:
        oldest = self.clock() - KEEP_SECONDS
        self.items = {k: v for k, v in self.items.items() if v["at"] >= oldest}

    def _save(self) -> None:
        part = self.path.with_suffix(".tmp")
        try:
            part.write_text(json.dumps(self.items), encoding="utf-8")
            os.replace(part, self.path)
        except OSError as e:
            raise NotRecorded(f"{self.path} can't be written ({type(e).__name__})") from None

    def get(self, key: str) -> dict | None:
        if self.broken:
            raise NotRecorded(self.broken)
        self._drop_old()
        return self.items.get(key)

    def put(self, key: str, state: str, result: dict | None = None) -> None:
        """Raises NotRecorded, and then remembers nothing new."""
        before = self.items.get(key)
        self.items[key] = {"state": state, "at": self.clock(), "result": result or {}}
        self._drop_old()
        try:
            self._save()
        except NotRecorded:
            if before is None:
                self.items.pop(key, None)
            else:
                self.items[key] = before
            raise



def make_server(cfg: Config, runner: Runner, done: Done | None = None,
                fans=None) -> ThreadingHTTPServer:
    """fans: gives the answer to GET /fans (Agent.fans)."""
    lock = threading.Lock()
    if done is None:
        done = Done(Path(cfg.log_dir) / "done.json")

    class Handler(BaseHTTPRequestHandler):
        server_version = "apex-morpheus"
        sys_version = ""
        # A client that connects and then stalls gives its thread up after this many seconds
        # (the request line, headers and body), not never
        timeout = READ_SECONDS

        def log_message(self, fmt, *args):  # the actions log says what matters
            pass

        def _answer(self, status: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _record(self, outcome: str, action="", value=None, request="", reason="") -> None:
            audit.info(json.dumps({"client": self.client_address[0], "outcome": outcome,
                                   "action": _clean(action, 40), "value": _clean(value),
                                   "request": _clean(request, 20), "reason": _clean(reason, 300)}))

        def _let_in(self) -> bool:
            if not allowed_client(self.client_address[0], cfg.allowed_clients):
                self._record("refused", self.path, reason="address not allowed")
                self._answer(403, {"refused": "not from an allowed address"})
                return False
            sent = self.headers.get("X-Morpheus-Key", "")
            if not hmac.compare_digest(sent.encode("utf-8", "replace"), cfg.key.encode()):
                self._record("refused", self.path, reason="no key or a wrong key")
                self._answer(401, {"refused": "no key or a wrong key"})
                return False
            return True

        def do_GET(self):
            if not self._let_in():
                return
            if self.path == "/health":
                return self._answer(200, {"ok": True, "version": VERSION, "actions": ALLOWED,
                                          "choices": choices(cfg),
                                          "booted_at": power.booted_at()})
            if self.path == "/fans" and fans is not None:
                return self._answer(200, fans())
            self._record("refused", self.path, reason="unknown path")
            self._answer(404, {"refused": "unknown path"})

        def do_POST(self):
            if not self._let_in():
                return
            if self.path != "/actions":
                self._record("refused", self.path, reason="unknown path")
                return self._answer(404, {"refused": "unknown path"})
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                size = -1
            if not 0 < size <= MAX_BODY:
                self._record("refused", reason="no body, or too large")
                return self._answer(413 if size > MAX_BODY else 400,
                                    {"refused": "send one small JSON body"})
            try:
                body = json.loads(self.rfile.read(size))
            except (ValueError, UnicodeDecodeError):
                body = None
            if not isinstance(body, dict) or set(body) - {"action", "value", "request"}:
                self._record("refused", reason="not a request this agent understands")
                return self._answer(400, {"refused": "send action, value and request only"})
            action, value, request = body.get("action"), body.get("value"), body.get("request", "")
            try:
                plan = check(cfg, action, value)
            except Refused as e:
                # 422: this action or value was refused. 403 stays for "not from an allowed
                # address", which says nothing about the action (APEX counts only this one)
                self._record("refused", action, value, request, str(e))
                return self._answer(422, {"refused": str(e)})
            if action in POWER and not (isinstance(request, str) and APPROVAL.fullmatch(request)):
                # Only with the APEX approval it was confirmed for, so done.json always knows a
                # repeat: a PC that comes back up is never shut down again for the same request
                why = f"{action} comes only with the APEX approval it was confirmed for (A-n)"
                self._record("refused", action, value, request, why)
                return self._answer(422, {"refused": why})
            if action != "ups_status" and done.broken:
                # A request without its approval key would skip the record: nothing that
                # changes the PC runs while the record can't be read (a UPS read changes nothing)
                self._record("failed", action, value, request, f"not run: {done.broken}")
                return self._answer(503, {"failed": f"not run: {done.broken}"})
            if not lock.acquire(timeout=LOCK_WAIT):
                self._record("failed", action, value, request, "another action is still running")
                return self._answer(503, {"failed": "another action is still running"})
            # The same approval again (APEX missed the answer and asks once more): the answer it
            # missed, not the action a second time, which could undo a later one. A UPS read is
            # always read anew
            seen = json.dumps([str(request), action, value]) \
                if request and action != "ups_status" else None
            try:
                before = done.get(seen) if seen is not None else None
                if seen is not None and before is None:
                    done.put(seen, "started")  # saved before anything runs
            except NotRecorded as e:
                lock.release()
                self._record("failed", action, value, request, f"not run: {e}")
                return self._answer(503, {"failed": f"not run: {e}"})
            if before is not None:
                lock.release()
                if before["state"] == "done":
                    self._record("done", action, value, request, "already done: not run again")
                    return self._answer(200, {"action": action, "value": value,
                                              **before["result"], "repeated": True})
                if before["state"] == "failed":
                    self._record("failed", action, value, request, "already failed: not run again")
                    return self._answer(502, {**before["result"], "repeated": True})
                if before["state"] == "not_added":
                    self._record("not_added", action, value, request,
                                 "already answered: not run again")
                    return self._answer(409, {**before["result"], "not_added": True,
                                              "repeated": True})
                # Started, and the agent stopped before it could say how it went
                why = "it may already have been done before the agent restarted: not run again"
                self._record("refused", action, value, request, why)
                return self._answer(409, {"refused": why})
            try:
                result = runner.run(plan)
                if seen is not None:
                    try:
                        done.put(seen, "done", result)
                    except NotRecorded as e:
                        # It stays "started" on disk: a repeat is refused, never run again
                        logger.error("%s: %s was done but is recorded as only started", e, request)
            except Failed as e:
                if seen is not None:
                    # Kept, not forgotten: it may have changed something before it failed (the
                    # display's AC timeout before the DC one), so a repeat gets this answer again
                    try:
                        done.put(seen, "failed", {"failed": str(e)})
                    except NotRecorded as not_saved:
                        logger.error("%s: %s failed but is recorded as only started",
                                     not_saved, request)
                self._record("failed", action, value, request, str(e))
                return self._answer(502, {"failed": str(e)})
            except NotAdded as e:
                # Nothing was scheduled by this call. Kept as such: a repeat gets this answer
                # again, never a second shutdown.exe that could then add it. 409 with not_added:
                # APEX doesn't count it, and tells Hunter it wasn't added
                answer = {"refused": str(e)}
                if seen is not None:
                    try:
                        done.put(seen, "not_added", answer)
                    except NotRecorded as not_saved:
                        logger.error("%s: %s was not added but is recorded as only started",
                                     not_saved, request)
                self._record("not_added", action, value, request, str(e))
                return self._answer(409, {**answer, "not_added": True})
            except Unsure as e:
                # It stays "started": a repeat is refused (409), never run again, and APEX counts
                # a 500 as unknown, not as the action's failure: so the log says unsure too
                self._record("unsure", action, value, request, str(e))
                return self._answer(500, {"failed": str(e)})
            except Exception as e:  # never the whole server
                # It may have changed something before it broke, so it stays "started": a repeat
                # is not run, and APEX counts a 500 as unknown, not as the action's failure
                logger.exception("Action %s went wrong", action)
                self._record("failed", action, value, request, type(e).__name__)
                return self._answer(500, {"failed": "the agent hit an error (see its log)"})
            finally:
                lock.release()
            self._record("done", action, value, request)
            self._answer(200, {"action": action, "value": value, **result})

        def _not_allowed(self):
            if self._let_in():
                self._record("refused", self.path, reason=f"method {self.command}")
                self._answer(405, {"refused": "method not allowed"})

        do_PUT = do_DELETE = do_PATCH = _not_allowed

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in cfg.listen_host else socket.AF_INET
        daemon_threads = True

    return Server((cfg.listen_host, cfg.listen_port), Handler)
