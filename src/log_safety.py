"""Keeps credentials out of logs.

httpx logs every request URL at INFO, and the Telegram Bot API puts the bot token in the URL
(https://api.telegram.org/bot<id>:<token>/getUpdates). Two layers:

1. quiet_http_loggers() sets the httpx and httpcore loggers to WARNING, so request URLs are
   not logged at all.
2. TokenRedactingFilter hides anything shaped like a bot token in every log line, from any
   logger, as a backstop: install() puts it on every record created from then on.

Call install() once at the start of each process (the API, the bot, the worker).
"""
import logging
import re

# bot<digits>:<token>, or the bare <digits>:<token>, with the colon possibly percent-encoded.
# The bot id before the colon is not secret and stays; the token after it does not.
# (?<!\d) starts a match only at the beginning of a digit run, so a long run of digits is
# scanned once (linear) instead of once per starting position (quadratic).
BOT_TOKEN = re.compile(r"(?<!\d)(\d{6,}(?::|%3[Aa]))[A-Za-z0-9_-]{30,}")
REDACTED = "[redacted]"
UNFORMATTABLE = "[log message could not be formatted; its contents were withheld]"
QUIET_LOGGERS = ("httpx", "httpcore")

_installed = False


def redact_tokens(text: str) -> str:
    return BOT_TOKEN.sub(lambda m: m.group(1) + REDACTED, text)


class TokenRedactingFilter(logging.Filter):
    """Rewrites a record so its message, traceback and stack no longer hold a bot token.
    Never drops a record."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            # A broken format call: the raw args may hold a token and the handler would print
            # them in its "Logging error" report, so withhold them. The record is still kept.
            record.msg, record.args = UNFORMATTABLE, None
        else:
            if BOT_TOKEN.search(message):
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
