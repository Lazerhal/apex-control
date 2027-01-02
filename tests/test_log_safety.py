"""Bot tokens stay out of logs: httpx at WARNING, and a filter on every record as a backstop."""
import asyncio
import logging
import os
import runpy
import subprocess
import sys

import httpx
import pytest

from src import log_safety
from src.log_safety import BOT_TOKEN, TokenRedactingFilter, redact_tokens
from tests.conftest import ROOT

# Shaped like a real token (digits, a colon, 35 characters) and obviously fake
TOKEN = "AAFakeTokenFakeTokenFakeToken12345-_x"
BOT = f"123456789:{TOKEN}"
URL = f"https://api.telegram.org/bot{BOT}/getUpdates"


@pytest.fixture
def isolated():
    """install() changes process-wide state: put it back afterwards."""
    factory, installed = logging.getLogRecordFactory(), log_safety._installed
    levels = {n: logging.getLogger(n).level for n in log_safety.QUIET_LOGGERS}
    for name in levels:
        logging.getLogger(name).setLevel(logging.NOTSET)
    log_safety._installed = False
    # The plain factory: other tests in this process import the bot and the API, which install
    logging.setLogRecordFactory(logging.LogRecord)
    yield
    logging.setLogRecordFactory(factory)
    log_safety._installed = installed
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)


# ── The httpx loggers ─────────────────────────────────────────────

async def get_me(client):
    return await client.get(URL)


async def test_httpx_does_not_log_request_urls_any_more(isolated, caplog):
    log_safety.install()
    caplog.set_level(logging.INFO)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as client:
        await get_me(client)
    assert TOKEN not in caplog.text and "api.telegram.org" not in caplog.text
    assert [r for r in caplog.records if r.name.startswith(("httpx", "httpcore"))] == []
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


async def test_without_install_httpx_does_log_the_url(isolated, caplog):
    # What the fix is for: at INFO httpx logs the whole URL
    caplog.set_level(logging.INFO)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as client:
        await get_me(client)
    assert TOKEN in caplog.text


async def test_the_filter_still_hides_the_token_if_httpx_is_set_back_to_info(isolated, caplog):
    log_safety.install()
    logging.getLogger("httpx").setLevel(logging.INFO)
    caplog.set_level(logging.INFO)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as client:
        await get_me(client)
    assert "api.telegram.org/bot123456789:[redacted]/getUpdates" in caplog.text
    assert TOKEN not in caplog.text and all(TOKEN not in r.getMessage() for r in caplog.records)


async def test_real_warnings_from_httpx_still_show(isolated, caplog):
    log_safety.install()
    logging.getLogger("httpx").warning("slow response")
    assert "slow response" in caplog.text


# ── The pattern and the filter ────────────────────────────────────

@pytest.mark.parametrize("text,expected", [
    (URL, "https://api.telegram.org/bot123456789:[redacted]/getUpdates"),
    (f"token is {BOT}.", "token is 123456789:[redacted]."),
    (f"bot{BOT}", "bot123456789:[redacted]"),
    (f"https://api.telegram.org/bot123456789%3A{TOKEN}/sendMessage",
     "https://api.telegram.org/bot123456789%3A[redacted]/sendMessage"),
    (f"{BOT} and again {BOT}", "123456789:[redacted] and again 123456789:[redacted]"),
    (f"1234567890:{'a' * 30}", "1234567890:[redacted]"),
    (f"bot123456%3a{'a' * 27}0_-?ok=1", "bot123456%3a[redacted]?ok=1"),
    (f"TELEGRAM_BOT_TOKEN={BOT}", "TELEGRAM_BOT_TOKEN=123456789:[redacted]"),
])
def test_tokens_are_redacted(text, expected):
    assert redact_tokens(text) == expected
    assert TOKEN not in redact_tokens(text)


@pytest.mark.parametrize("text", [
    "2026-12-09 20:08:09,123 INFO src.bot: started",
    "listening on localhost:8001", "http://127.0.0.1:11434/api/chat", "10:30:00",
    "Forge job APX-1: npm ci in .; going on without it",
    "id 123456:short", f"{'a' * 40}", f"abc:{TOKEN}", "uuid 4f1c2d3e-aaaa-bbbb-cccc-0123456789ab",
    "https://example.com/a/b?c=1:2",
    f"12345:{TOKEN}", f"123456:{'a' * 29}",
])
def test_other_text_is_left_alone(text):
    assert redact_tokens(text) == text
    assert not BOT_TOKEN.search(text)


# ── Cloudflare tunnel tokens and JWTs ─────────────────────────────

def tunnel_token(secret: str = "fakefakefakefakefake~~~???>>>") -> str:
    """Shaped like a real tunnel token (base64 of {"a","t","s"}), put together here so no
    scanner takes this file for a leak. The default secret puts / and + into the base64."""
    import base64
    import json
    fields = {"a": "0123456789abcdef0123456789abcdef", "t": "11111111-2222-3333-4444-555555555555",
              "s": secret}
    return base64.b64encode(json.dumps(fields, separators=(",", ":")).encode()).decode()


TUNNEL = tunnel_token()
JWT = "eyJhbGciOiJIUzI1NiJ9" + "a" * 20 + ".eyJzdWIiOiIxIn0.c2lnbmF0dXJlc2lnbmF0dXJl"


@pytest.mark.parametrize("text,expected", [
    # What `cloudflared service install <token>` puts in ExecStart, and so in ps and systemctl show
    (f"/usr/bin/cloudflared --no-autoupdate tunnel run --token {TUNNEL}",
     "/usr/bin/cloudflared --no-autoupdate tunnel run --token [redacted]"),
    (f"--token={TUNNEL}", "--token=[redacted]"),
    (f"cloudflared service install {TUNNEL}", "cloudflared service install [redacted]"),
    (f"TUNNEL_TOKEN={TUNNEL}", "TUNNEL_TOKEN=[redacted]"),
    (f"CLOUDFLARE_TUNNEL_TOKEN='{TUNNEL}'", "CLOUDFLARE_TUNNEL_TOKEN=[redacted]"),
    (f'"token": "{TUNNEL}"', '"token": "[redacted]"'),
    # Any shape after --token or TUNNEL_TOKEN=
    ("tunnel run --token abc123", "tunnel run --token [redacted]"),
    ("TUNNEL_TOKEN = abc123", "TUNNEL_TOKEN = [redacted]"),
    (f"auth failed for {JWT}, retrying", "auth failed for [redacted], retrying"),
    (f"GET /verify/{JWT}?next=/", "GET /verify/[redacted]?next=/"),
    # A short header ({"alg":"HS256"}, 20 characters) and a short payload
    ("GET /verify/eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln ok", "GET /verify/[redacted] ok"),
    ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.", "[redacted]"),
    (f"https://example.test/auth/{TUNNEL}", "https://example.test/auth/[redacted]"),
    (f"{TUNNEL} and {BOT}", "[redacted] and 123456789:[redacted]"),
])
def test_tunnel_tokens_and_jwts_are_redacted(text, expected):
    assert redact_tokens(text) == expected
    assert TUNNEL not in redact_tokens(text) and TUNNEL[8:40] not in redact_tokens(text)


@pytest.mark.parametrize("text", [
    "/usr/bin/cloudflared --no-autoupdate tunnel run --token-file /etc/cloudflared/tunnel.token",
    "TUNNEL_TOKEN_FILE=/etc/cloudflared/tunnel.token", "--token --other", "eyJ short",
    # A package-lock hash can hold eyJ inside a longer base64 run
    "sha512-V7Qr52IhZmdKPVr+Vtw8o+WLsQJYCTd8loIfpDaMRWGUZfBOYEJeyJIkqGIDMZPwPx24pUMfwSxxI8phr/MbOA==",
])
def test_tunnel_flags_without_a_token_are_left_alone(text):
    assert redact_tokens(text) == text


def test_the_filter_hides_a_tunnel_token_in_a_log_record():
    record = make_record("cloudflared exited: %s", (f"tunnel run --token {TUNNEL}",))
    assert TokenRedactingFilter().filter(record) is True
    assert record.getMessage() == "cloudflared exited: tunnel run --token [redacted]"


def test_the_tunnel_patterns_are_fast_on_long_runs():
    import time
    for text in ("eyJ" * 20_000, "A" * 50_000, "--token " * 10_000, "TUNNEL_TOKEN_" * 10_000,
                 "A_" * 30_000 + "TUNNEL_TOKEN"):
        start = time.perf_counter()
        redact_tokens(text)
        assert time.perf_counter() - start < 0.5


def make_record(msg, args=(), exc_info=None, stack_info=None):
    return logging.LogRecord("t", logging.INFO, __file__, 1, msg, args, exc_info, sinfo=stack_info)


def test_the_filter_covers_arguments_tracebacks_and_stacks():
    record = make_record("request to %s failed", (httpx.URL(URL),))
    assert TokenRedactingFilter().filter(record) is True  # never drops a record
    assert record.getMessage() == "request to https://api.telegram.org/bot123456789:[redacted]/getUpdates failed"

    try:
        raise httpx.ConnectError(f"cannot reach {URL}")
    except httpx.ConnectError:
        import sys as system
        record = make_record("failed", exc_info=system.exc_info())
    TokenRedactingFilter().filter(record)
    assert TOKEN not in logging.Formatter().format(record)
    assert "ConnectError" in logging.Formatter().format(record) and "[redacted]" in record.exc_text

    record = make_record("where", stack_info=f"Stack: {BOT}")
    TokenRedactingFilter().filter(record)
    assert TOKEN not in logging.Formatter().format(record)


def test_the_filter_leaves_clean_records_as_they_were():
    record = make_record("count %d of %s", (3, "x"))
    TokenRedactingFilter().filter(record)
    assert record.msg == "count %d of %s" and record.args == (3, "x")
    assert record.getMessage() == "count 3 of x"


def test_named_format_arguments_are_removed_after_redaction():
    record = make_record("request %(url)s returned %(status)d", ({"url": URL, "status": 503},))

    assert TokenRedactingFilter().filter(record) is True
    assert record.args is None
    assert record.getMessage() == (
        "request https://api.telegram.org/bot123456789:[redacted]/getUpdates returned 503"
    )


def test_cached_exception_text_is_redacted_without_discarding_the_message():
    record = make_record("attempt %d failed", (2,))
    # A formatter can leave cached exception text on a record without exc_info.
    record.exc_text = f"RuntimeError: cannot reach {URL}"

    assert TokenRedactingFilter().filter(record) is True
    assert record.args == (2,)
    assert logging.Formatter().format(record) == (
        "attempt 2 failed\n"
        "RuntimeError: cannot reach https://api.telegram.org/bot123456789:[redacted]/getUpdates"
    )


def test_a_broken_log_call_is_replaced_by_a_sanitized_message():
    record = make_record("needs a number: %d", (BOT,))
    assert TokenRedactingFilter().filter(record) is True
    assert record.args is None
    assert record.getMessage() == log_safety.UNFORMATTABLE
    assert TOKEN not in record.getMessage()


async def test_a_broken_log_call_leaks_no_token_to_stderr(isolated, capsys):
    log_safety.install()
    logger = logging.getLogger("broken.call")
    handler = logging.StreamHandler()  # stderr, as a real process has
    logger.addHandler(handler)
    logger.propagate = False
    try:
        logger.error("needs a number: %d for %s", BOT, URL)
        logger.error(f"token in the template {BOT} and %d", "text")
    finally:
        logger.removeHandler(handler)
        logger.propagate = True
    captured = capsys.readouterr()
    assert TOKEN not in captured.err and TOKEN not in captured.out
    assert "Logging error" not in captured.err
    assert log_safety.UNFORMATTABLE in captured.err


def test_the_token_pattern_is_fast_on_a_long_run_of_digits():
    import time
    for text in ("1" * 10_000, "1" * 10_000 + ":", "x" + "1" * 10_000 + "!"):
        start = time.perf_counter()
        assert redact_tokens(text) == text
        assert time.perf_counter() - start < 0.5
    # A token after a long run of digits is still found
    assert TOKEN not in redact_tokens("9" * 10_000 + " " + BOT)


async def test_tokens_are_hidden_from_every_logger_and_handler(isolated, caplog):
    log_safety.install()
    caplog.set_level(logging.DEBUG)
    logging.getLogger("some.other.module").info("calling %s", URL)
    logging.getLogger("uvicorn.error").error("with a token: %s", BOT)
    try:
        raise RuntimeError(URL)
    except RuntimeError:
        logging.getLogger("anything").exception("boom")
    assert TOKEN not in caplog.text
    assert caplog.text.count("[redacted]") >= 3


def test_install_twice_is_safe(isolated):
    log_safety.install()
    first = logging.getLogRecordFactory()
    log_safety.install()
    assert logging.getLogRecordFactory() is first


@pytest.mark.parametrize("name", ["httpx", "httpcore"])
def test_reinstall_restores_http_log_level_and_keeps_warnings(isolated, caplog, name):
    log_safety.install()
    logging.getLogger(name).setLevel(logging.DEBUG)
    log_safety.install()
    caplog.set_level(logging.DEBUG)
    child = logging.getLogger(f"{name}.test_transport")

    child.info("request %s", URL)
    child.warning("retrying %s", URL)

    assert caplog.record_tuples == [
        (child.name, logging.WARNING,
         "retrying https://api.telegram.org/bot123456789:[redacted]/getUpdates")
    ]


def test_install_preserves_existing_record_factory_for_handlers_added_later(isolated, capsys):
    def prior_factory(*args, **kwargs):
        record = logging.LogRecord(*args, **kwargs)
        record.component = "transport"
        return record

    logging.setLogRecordFactory(prior_factory)
    log_safety.install()
    logger = logging.getLogger("test_log_safety.late_handler")
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(component)s: %(message)s"))
    logger.addHandler(handler)
    try:
        logger.warning("request %s", URL)
    finally:
        logger.removeHandler(handler)
        handler.close()

    assert capsys.readouterr().err == (
        "transport: request https://api.telegram.org/bot123456789:[redacted]/getUpdates\n"
    )


# ── The processes install it ──────────────────────────────────────

def level_after_importing(code: str) -> str:
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=os.environ.copy(),
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.mark.parametrize("module", ["src.telegram_bot.bot", "src.main"])
def test_the_bot_and_the_api_install_it(module):
    code = (f"import logging, {module}\n"
            "print(logging.getLogger('httpx').level, logging.getLogger('httpcore').level, "
            "logging.getLogRecordFactory().__name__)")
    assert level_after_importing(code) == f"{logging.WARNING} {logging.WARNING} factory"


def test_the_worker_installs_it(isolated, monkeypatch):
    monkeypatch.setattr(asyncio, "run", lambda coro: coro.close() or 0)
    with pytest.raises(SystemExit):
        runpy.run_module("src.forge_worker.__main__", run_name="__main__")
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogRecordFactory().__name__ == "factory"


# ── The database's echo ───────────────────────────────────────────

async def test_what_is_saved_stays_out_of_the_database_echo(client, caplog, monkeypatch):
    """DEBUG=true has SQLAlchemy log every statement: the statement may show, what it saves may not."""
    from src.db.session import engine
    monkeypatch.setattr(engine.sync_engine, "echo", True)
    res = await client.post("/api/ideas", json={"title": "A private title", "raw_description": "My own words"})
    assert res.status_code == 201
    assert "INSERT INTO ideas" in caplog.text
    assert "private title" not in caplog.text and "My own words" not in caplog.text


async def test_what_is_saved_stays_out_of_database_errors(client):
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    from src.db.session import engine
    async with engine.connect() as connection:
        with pytest.raises(DBAPIError) as failed:
            await connection.execute(text("select cast(:said as text) from no_such_table"), {"said": "My own words"})
    assert "no_such_table" in str(failed.value) and "My own words" not in str(failed.value)
