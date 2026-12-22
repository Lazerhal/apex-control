"""The agent's door for APEX Core: a small HTTP server on 127.0.0.1 (listen_host, listen_port).

    GET  /health    the agent's version and what it may do (actions.choices)
    POST /actions   {"action": "power_plan", "value": "balanced", "request": "A-12"}

Every request needs the key in X-Morpheus-Key and must come from an allowed address
(allowed_clients). Every action asked for is written to the actions log, done, refused or
failed, with who asked and the APEX approval it came with; the key never is. One action runs at
a time.
"""
import hmac
import ipaddress
import json
import logging
import socket
import threading
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import VERSION
from .actions import ALLOWED, Failed, Refused, Runner, check, choices
from .config import Config

MAX_BODY = 4096
# How long a request waits for the action before it. Then it gets 503, and APEX tries again
LOCK_WAIT = 5
# How many done approvals the agent remembers, so a repeated one is not run twice
REMEMBERED = 200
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


def make_server(cfg: Config, runner: Runner) -> ThreadingHTTPServer:
    lock = threading.Lock()
    # The last actions done, by APEX's approval (request): one approval is done once
    done: OrderedDict = OrderedDict()

    class Handler(BaseHTTPRequestHandler):
        server_version = "apex-morpheus"
        sys_version = ""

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
                                          "choices": choices(cfg)})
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
                self._record("refused", action, value, request, str(e))
                return self._answer(403, {"refused": str(e)})
            if not lock.acquire(timeout=LOCK_WAIT):
                self._record("failed", action, value, request, "another action is still running")
                return self._answer(503, {"failed": "another action is still running"})
            # The same approval again (APEX missed the answer and asks once more): the answer it
            # missed, not the action a second time, which could undo a later one
            # (A UPS read is always read anew)
            seen = (str(request), action, json.dumps(value)) \
                if request and action != "ups_status" else None
            if seen is not None and seen in done:
                result = done[seen]
                lock.release()
                self._record("done", action, value, request, "already done: not run again")
                return self._answer(200, {"action": action, "value": value, **result,
                                          "repeated": True})
            try:
                result = runner.run(plan)
                if seen is not None:
                    done[seen] = result
                    while len(done) > REMEMBERED:
                        done.popitem(last=False)
            except Failed as e:
                self._record("failed", action, value, request, str(e))
                return self._answer(502, {"failed": str(e)})
            except Exception as e:  # never the whole server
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
