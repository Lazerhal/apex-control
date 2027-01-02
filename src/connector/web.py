"""The Claude connector for Claude on the web: the tools that read, and only those (README: "Claude on
the web").

It is a door of its own, not a route of APEX's API: a second listener on this PC (127.0.0.1:8160) that
holds nothing but this file, so the address the Cloudflare tunnel sends here can't lead to anything
else, however the tunnel is set up. Without all four APEX_CONNECTOR_WEB_ settings nothing listens.

Cloudflare Access signs Hunter in, in front of the tunnel, and adds a signed statement of who it let in
to each request (Cf-Access-Jwt-Assertion). This file checks that statement itself, on every request:
signed by his own Cloudflare team, for this one Access application, still valid, and naming his address.
So a tunnel without Access in front of it, another application's sign-in, a service token or anyone
else's login all get nothing.

Check the whole chain: python -m src.connector.web
"""
import asyncio
import contextlib
import ipaddress
import logging
import re
import socket
import sys
import time

import httpx
import uvicorn
from fastapi import HTTPException, Request, Response
from fastapi.responses import JSONResponse
from jose import jwt
from jose.exceptions import ExpiredSignatureError, JWTClaimsError
from starlette.requests import ClientDisconnect

from src.api.routers import connector
from src.config import CONNECTOR_WEB_SETTINGS, get_settings
from src.rate_limit import FailureLimiter

logger = logging.getLogger(__name__)

HOST, PORT = "127.0.0.1", 8160
# Claude wants the address it is given to be the one Access names as protected, which has no path. The
# second is the usual one for MCP, for a client that puts it there itself
PATHS = {"/", "/mcp"}
ACTOR = "claude:web"
STATEMENT = "cf-access-jwt-assertion"
# A web page that asks says where it is from. Claude's servers have no reason to; if they do, it is this
CLAUDE = {"https://claude.ai", "https://claude.com"}

REQUESTS = FailureLimiter(limit=120, window=60)
# Calls answered at the same time; more wait their turn, so APEX keeps its database connections
AT_ONCE = asyncio.Semaphore(4)
# Refusals a minute that still get a line in the log
REFUSALS = FailureLimiter(limit=5, window=60)

LEEWAY_SECONDS = 30
# For one request, its wait for a turn and the reading of it included
ANSWER_SECONDS = 45
LONGEST_STATEMENT = 8_192


# ── Cloudflare's keys ─────────────────────────────────────────────

class NoKeys(Exception):
    """Cloudflare's keys can't be read, so nobody can be let in."""


async def read_keys(team: str) -> dict[str, dict]:
    """The public keys the team signs with now, by their id. The address comes from the settings, never
    from a request."""
    async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
        answer = await client.get(f"https://{team}/cdn-cgi/access/certs")
    answer.raise_for_status()
    return {key["kid"]: key for key in answer.json()["keys"]
            if key.get("kty") == "RSA" and isinstance(key.get("kid"), str)}


class Keys:
    """Cloudflare changes its keys every few weeks. They are read again once an hour, and for an unknown
    key id, but never more often than every 30 seconds, whatever is sent here."""
    AGAIN, WAIT, LONGEST, SECONDS = 3_600, 30, 24 * 3_600, 8

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.forget()

    def forget(self) -> None:
        self._keys: dict[str, dict] = {}
        self._read_at = self._tried_at = None
        self._lock = asyncio.Lock()
        self._refresh: asyncio.Task | None = None

    def _age(self, moment) -> float:
        return float("inf") if moment is None else self.clock() - moment

    async def _read(self, team: str) -> None:
        async with self._lock:
            if self._age(self._tried_at) <= self.WAIT:
                return
            self._tried_at = self.clock()
            try:
                async with asyncio.timeout(self.SECONDS):
                    self._keys = await read_keys(team)
                self._read_at = self._tried_at
            except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError, AttributeError) as e:
                logger.warning("Cloudflare's keys for the Claude connector could not be read: %s",
                               type(e).__name__)

    async def get(self, team: str, kid: str) -> dict | None:
        age = self._age(self._read_at)
        if kid in self._keys and age <= self.LONGEST:
            # Cloudflare being slow or away for a while is no reason to keep Hunter waiting, or out
            if age > self.AGAIN and self._age(self._tried_at) > self.WAIT \
                    and (self._refresh is None or self._refresh.done()):
                self._refresh = asyncio.create_task(self._read(team))
            return self._keys[kid]
        await self._read(team)
        if self._age(self._read_at) > self.LONGEST or (kid not in self._keys and self._read_at != self._tried_at):
            raise NoKeys
        return self._keys.get(kid)


KEYS = Keys()


# ── Who may ask ───────────────────────────────────────────────────

async def _wrong_with(statement: str) -> str | None:
    """Why this doesn't show that Cloudflare Access let Hunter in here, for the log. None: it does."""
    settings = get_settings()
    unreadable = "its Cloudflare sign-in can't be read"
    if len(statement) > LONGEST_STATEMENT:
        return unreadable
    try:
        head = jwt.get_unverified_header(statement)
        if head.get("alg") != "RS256" or not isinstance(head.get("kid"), str):
            return unreadable
        key = await KEYS.get(settings.apex_connector_web_team, head["kid"])
        if key is None:
            return "its sign-in is not signed by your Cloudflare team (APEX_CONNECTOR_WEB_TEAM)"
        claims = jwt.decode(
            statement, key, algorithms=["RS256"], audience=settings.apex_connector_web_aud,
            issuer=f"https://{settings.apex_connector_web_team}",
            # jose lets a statement without these through unless they are asked for
            options={"require_aud": True, "require_iss": True, "require_exp": True, "require_iat": True,
                     "leeway": LEEWAY_SECONDS})
    except NoKeys:
        raise
    except ExpiredSignatureError:
        return "its Cloudflare sign-in is over. If that is every time, this PC's clock is ahead"
    except JWTClaimsError as e:  # jose's own fixed sentences say which claim it is
        said = str(e)
        if "not yet valid" in said:
            return "its Cloudflare sign-in starts later than it is on this PC: the clock here is behind"
        if "audience" in said:
            return "its Cloudflare sign-in is for another application (see APEX_CONNECTOR_WEB_AUD)"
        if "issuer" in said:
            return "its Cloudflare sign-in is from another team (see APEX_CONNECTOR_WEB_TEAM)"
        return unreadable
    except Exception:  # whatever is wrong with it, it is not a statement that lets anyone in
        return unreadable
    if claims.get("type") != "app":  # "org" is the team-wide sign-in
        return "its Cloudflare sign-in is not for an application"
    email = claims.get("email")  # a service token has none
    if not isinstance(email, str) or email.strip().lower() != settings.apex_connector_web_email:
        return "its Cloudflare sign-in is not by the address in APEX_CONNECTOR_WEB_EMAIL"
    return None


def _from_this_pc(request: Request) -> bool:
    """Whether a program on this PC asks, as cloudflared does."""
    try:
        return ipaddress.ip_address(request.client.host if request.client else "").is_loopback
    except ValueError:
        return False


def _log_refusal(why: str) -> None:
    if not REFUSALS.retry_after("any"):
        REFUSALS.record_failure("any")
        logger.warning("The Claude connector's web address refused a request: %s", why)


async def let_in(request: Request) -> None:
    """Refuses everyone but Hunter, signed in through Cloudflare Access."""
    settings = get_settings()
    if settings.connector_web_problems or not _from_this_pc(request):
        raise HTTPException(404, "Not Found")
    hosts = [host.lower().removesuffix(":443") for host in request.headers.getlist("host")]
    if hosts != [settings.apex_connector_web_host]:
        _log_refusal("it asked for another address than the one in APEX_CONNECTOR_WEB_HOST")
        raise HTTPException(404, "Not Found")
    statements = request.headers.getlist(STATEMENT)
    if not statements:
        wrong = "it had no Cloudflare sign-in. Unless that was the check, is Cloudflare Access on for it?"
    elif len(statements) > 1:
        wrong = "it had more than one Cloudflare sign-in"
    elif "sec-fetch-site" in request.headers or set(request.headers.getlist("origin")) - CLAUDE:
        wrong = "it came from a web page, not from Claude"
    else:
        try:
            wrong = await _wrong_with(statements[0])
        except NoKeys:
            raise HTTPException(503, "The sign-in can't be checked just now",
                                headers={"Retry-After": "60"}) from None
    if wrong:
        _log_refusal(wrong)
        raise HTTPException(403, "Forbidden")


# ── The door ──────────────────────────────────────────────────────

async def _answer(request: Request) -> Response:
    await let_in(request)
    if request.scope["path"] not in PATHS:  # request.url would read "/mcp%3Fx" as "/mcp"
        _log_refusal("it asked for a page that isn't there. Claude needs the address with nothing after the name")
        raise HTTPException(404, "Not Found")
    if request.method != "POST":  # no streams to GET, no sessions to DELETE. Clients try, so no log line
        raise HTTPException(405, "Method Not Allowed", headers={"Allow": "POST"})
    if wait := REQUESTS.retry_after("any"):
        _log_refusal(f"there were more than {REQUESTS.limit} in a minute")
        raise HTTPException(429, "Too many requests to the connector", headers={"Retry-After": str(wait)})
    REQUESTS.record_failure("any")
    try:
        async with asyncio.timeout(ANSWER_SECONDS), AT_ONCE:
            return await connector.handle(request, connector.READ, ACTOR)
    except TimeoutError:
        raise HTTPException(503, "That took too long", headers={"Retry-After": "10"}) from None


async def app(scope, receive, send) -> None:
    """All there is behind the connector's web address."""
    if scope["type"] != "http":
        return
    try:
        answer = await _answer(Request(scope, receive))
    except HTTPException as e:
        answer = JSONResponse({"detail": e.detail}, e.status_code, headers=e.headers)
    except ClientDisconnect:
        return
    except Exception:
        logger.exception("The Claude connector's web address failed")
        answer = JSONResponse({"detail": "Internal Server Error"}, 500)
    answer.headers["Cache-Control"] = "no-store"
    await answer(scope, receive, send)


class _Server(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self):
        yield  # stopping is up to APEX's own server, which ends this one


def _socket() -> socket.socket:
    found = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        found.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        found.bind((HOST, PORT))
        found.listen()  # only now is it known whether something else has the port
    except OSError:
        found.close()
        raise
    return found


async def _serve(server: uvicorn.Server, sock: socket.socket) -> None:
    try:
        await server.serve(sockets=[sock])
    except Exception:
        logger.exception("The Claude connector's web address failed")
    finally:
        sock.close()  # closed, a caller is refused at once instead of waiting for an answer
        if not server.should_exit:
            logger.error("The Claude connector is closed to the web until APEX restarts")


@contextlib.asynccontextmanager
async def listening():
    """Listens while APEX runs, if it is set up. Trouble here never keeps APEX itself from starting."""
    settings = get_settings()
    problems = settings.connector_web_problems
    if problems:
        if any(getattr(settings, name) for name, *_ in CONNECTOR_WEB_SETTINGS):  # begun, but not done
            print(f"The Claude connector stays closed to the web: {'; '.join(problems)}", flush=True)
        yield
        return
    try:
        sock = _socket()
    except OSError as e:
        logger.error("The Claude connector stays closed to the web: %s:%s can't be used (%s)", HOST, PORT, e)
        yield
        return
    # No access_log=False here: uvicorn would switch off the access log of APEX's own server with it
    server = _Server(uvicorn.Config(
        app, lifespan="off", ws="none", log_config=None, server_header=False,
        proxy_headers=False,  # who is asking is settled by the signed statement alone
        # The tunnel keeps idle connections for 90 seconds: closing them sooner can meet a request
        # already on its way, which Cloudflare shows as a 502
        timeout_keep_alive=100, limit_concurrency=200, timeout_graceful_shutdown=1))
    serving = asyncio.create_task(_serve(server, sock))
    while not server.started and not serving.done():
        await asyncio.sleep(0.01)
    if server.started:
        print(f"The Claude connector is open to Claude on the web, reading only: {HOST}:{PORT}", flush=True)
    try:
        yield
    finally:
        server.should_exit = True
        await serving


# ── The check ─────────────────────────────────────────────────────

PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}


async def check() -> bool:
    """Says step by step whether it is set up, and that it is closed to someone who didn't sign in. The
    AUD tag, the address and the tunnel's route only show in a real sign-in, and it says so."""
    settings = get_settings()
    good = True

    def say(ok: bool, text: str) -> None:
        nonlocal good
        good = good and ok
        print(("ok      " if ok else "PROBLEM ") + text)

    if problems := settings.connector_web_problems:
        say(False, f"it is off: {'; '.join(problems)}")
        return False
    say(True, "all four settings are there and have the right form")
    try:
        found = await read_keys(settings.apex_connector_web_team)
        say(bool(found), f"Cloudflare gives {len(found)} keys for your team")
    except Exception as e:
        say(False, f"Cloudflare's keys can't be read ({type(e).__name__}): is APEX_CONNECTOR_WEB_TEAM right?")
    host = settings.apex_connector_web_host
    try:
        async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
            closed = (await client.post(f"http://{HOST}:{PORT}", json=PING, headers={"Host": host})).status_code
        say(closed == 403, "APEX listens, and refuses a request without a sign-in" if closed == 403 else
            f"APEX's own door answered {closed}, not 403: restart apex-api if you changed .env")
    except httpx.HTTPError:
        say(False, f"nothing listens on {HOST}:{PORT}: restart apex-api, then look at its log")
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
            answer = await client.post(f"https://{host}", json=PING,
                                       headers={"Accept": "application/json, text/event-stream"})
    except httpx.HTTPError as e:
        say(False, f"https://{host} can't be reached ({type(e).__name__}): is the tunnel's route there?")
        return good
    say(*_outside(answer, host))
    if good:
        print("\nNow connect it in Claude. Only that shows that the AUD tag, your address and the tunnel's\n"
              "route are right. If it doesn't connect, APEX says why:\n"
              "  sudo journalctl -u apex-api --since '10 min ago' | grep 'Claude connector'")
    return good


def _outside(answer: httpx.Response, host: str) -> tuple[bool, str]:
    """What the public address said to someone who didn't sign in."""
    asks = answer.headers.get("www-authenticate", "")
    if answer.status_code == 401 and asks.lower().startswith("bearer ") \
            and f'resource_metadata="https://{host}/' in asks:
        return True, "from the internet, Cloudflare asks for a sign-in that Claude can do"
    if answer.status_code in (301, 302, 303, 307) and re.match(
            r"https://[\w-]+\.cloudflareaccess\.com/", answer.headers.get("location", ""), re.ASCII):
        return False, "Cloudflare Access is there, but Managed OAuth is off, so Claude can't sign in"
    if answer.status_code in (403, 404) and answer.text in ('{"detail":"Forbidden"}', '{"detail":"Not Found"}'):
        return False, "the request reached APEX, which refused it: Cloudflare Access is missing in front. Take " \
                      "the tunnel's route away until it is there"
    return False, f"the public address answered {answer.status_code}, not Cloudflare's 401"


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(check()) else 1)
