"""Keeps credentials out of logs.

httpx logs every request URL at INFO, and the Telegram Bot API puts the bot token in the URL
(https://api.telegram.org/bot<id>:<token>/getUpdates). Two layers:

1. quiet_http_loggers() sets the httpx and httpcore loggers to WARNING, so request URLs are
   not logged at all.
2. TokenRedactingFilter hides anything shaped like a bot token, a Cloudflare tunnel token or a
   JWT in every log line, from any logger, as a backstop: install() puts it on every record
   created from then on.

Call install() once at the start of each process (the API, the bot, the worker).
"""
import logging
import re

# bot<digits>:<token>, or the bare <digits>:<token>, with the colon possibly percent-encoded.
# The bot id before the colon is not secret and stays; the token after it does not.
# (?<!\d) starts a match only at the beginning of a digit run, so a long run of digits is
# scanned once (linear) instead of once per starting position (quadratic).
BOT_TOKEN = re.compile(r"(?<!\d)(\d{6,}(?::|%3[Aa]))[A-Za-z0-9_-]{30,}")
# A Cloudflare tunnel token is base64 of {"a":<account>,"t":<tunnel id>,"s":<secret>}, so it
# starts eyJ (the base64 of {"); a JWT starts the same way and is matched with its dots, so the
# whole JWT goes, short header or long. Not inside a longer base64 run (a package-lock hash can hold "eyJ"); a / before
# it still counts as a start, so a JWT in a URL path (/eyJ...) is caught. The lookbehind starts a
# match only at the start of such a run, so a long run is scanned once.
TUNNEL_TOKEN = re.compile(
    r"(?<![A-Za-z0-9+_-])eyJ(?:"
    # A JWT: header.payload[.signature], whatever the header's length ({"alg":"HS256"} is 20)
    r"[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}(?:\.[A-Za-z0-9_-]*)?"
    # A tunnel token: one long base64 run, no dots
    r"|[A-Za-z0-9+/_-]{30,}={0,2}(?:\.[A-Za-z0-9+/_=-]+){0,2})")
# The token as a value, whatever its shape: cloudflared --token <x> or --token=<x> (not
# --token-file, whose value is a path), and TUNNEL_TOKEN=<x> or CLOUDFLARE_TUNNEL_TOKEN=<x>
# (not TUNNEL_TOKEN_FILE).
TOKEN_VALUE = re.compile(r"((?<![\w-])--token(?:=|\s+)|(?<![A-Za-z0-9-])(?:[A-Z]+_)?TUNNEL_TOKEN\s*=\s*)"
                         r"(['\"]?)(?!-)[^\s'\"]+\2")
REDACTED = "[redacted]"
UNFORMATTABLE = "[log message could not be formatted; its contents were withheld]"
QUIET_LOGGERS = ("httpx", "httpcore")

_installed = False


def redact_tokens(text: str) -> str:
    text = BOT_TOKEN.sub(lambda m: m.group(1) + REDACTED, text)
    text = TOKEN_VALUE.sub(lambda m: m.group(1) + REDACTED, text)
    return TUNNEL_TOKEN.sub(REDACTED, text)


def has_token(text: str) -> bool:
    return any(p.search(text) for p in (BOT_TOKEN, TOKEN_VALUE, TUNNEL_TOKEN))


class TokenRedactingFilter(logging.Filter):
    """Rewrites a record so its message, traceback and stack no longer hold a token.
    Never drops a record."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            # A broken format call: the raw args may hold a token and the handler would print
            # them in its "Logging error" report, so withhold them. The record is still kept.
            record.msg, record.args = UNFORMATTABLE, None
        else:
            if has_token(message):
                # Formatted here, so a token inside an argument (a URL object) is caught too
                record.msg, record.args = redact_tokens(message), None
        if record.exc_info and not record.exc_text:
            # Exception text often quotes the request URL; format it now, redacted, so the
            # handler's formatter reuses it
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact_tokens(record.exc_text)
        if record.stack_info:
            record.stack_info = redact_tokens(record.stack_info)
        return True


def quiet_http_loggers() -> None:
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def install() -> None:
    """Quiets the HTTP loggers and puts the filter on every log record from now on (a record
    factory, so handlers added later, such as uvicorn's, are covered too). Safe to call twice."""
    global _installed
    quiet_http_loggers()
    if _installed:
        return
    _installed = True
    token_filter, make_record = TokenRedactingFilter(), logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = make_record(*args, **kwargs)
        token_filter.filter(record)
        return record
    logging.setLogRecordFactory(factory)
