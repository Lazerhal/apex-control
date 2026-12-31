"""How Austin's replies get to Telegram when the connection is bad.

A reply that times out is sent again, a few times, a little later each time. Telegram has no way
to ask whether a message arrived, so what went wrong decides:

- The connection was never made (or no connection was free): Telegram never got the message, so
  sending it again can't show it twice. Tried again up to len(WAITS) times.
- The message may have gone out and only the answer was lost: sent again once (MAX_UNCONFIRMED),
  since that can show the reply twice. READ_TIMEOUT is longer than the library's 5 seconds, so a
  slow answer is waited for instead of taken for a lost one.
- Telegram answered, whatever it said: never sent again here.

Most commands run one at a time, so a reply being sent again holds up the next command: no try
starts more than HOLD_SECONDS after the first.

Only replies to a message of the owner's are sent again here (replying() is on around each
handler, see owner_only in bot.py). The notices and the morning brief have their own retries.
"""
import asyncio
import contextlib
import logging
import time
from contextvars import ContextVar

import httpx
from telegram.error import BadRequest, NetworkError
from telegram.request import HTTPXRequest

logger = logging.getLogger(__name__)

WAITS = (1, 4)  # seconds before the 2nd and 3rd try
MAX_UNCONFIRMED = 1  # sent again after an answer was lost: at most this often
READ_TIMEOUT = 10
HOLD_SECONDS = 20
POOL_SIZE = 256  # what the library gives a bot by default
# Raised before anything of the request has gone out
NOT_SENT = (httpx.ConnectTimeout, httpx.ConnectError, httpx.PoolTimeout)

_replying: ContextVar[bool] = ContextVar("replying", default=False)


def may_have_arrived(error: Exception) -> bool:
    """Whether a send that failed with this error may have reached the chat all the same."""
    return (isinstance(error, NetworkError) and not isinstance(error, BadRequest)
            and not isinstance(error.__cause__, NOT_SENT))


@contextlib.contextmanager
def replying():
    """Around the handling of a message: what it sends, also from tasks it starts, is a reply."""
    token = _replying.set(True)
    try:
        yield
    finally:
        _replying.reset(token)


class ReplyRequest(HTTPXRequest):
    """The bot's connection to Telegram, which sends a reply again when it did not get through."""

    def __init__(self, **kwargs):
        super().__init__(**{"connection_pool_size": POOL_SIZE, "read_timeout": READ_TIMEOUT, **kwargs})

    async def do_request(self, url, method, *args, **kwargs):
        # Anything else (typing, downloads, notices) is tried once. The URL holds the bot token:
        # it is never logged
        retry = _replying.get() and url.rsplit("/", 1)[-1] == "sendMessage"
        unconfirmed = tries = 0
        started = time.monotonic()
        while True:
            tries += 1
            try:
                return await super().do_request(url, method, *args, **kwargs)
            except NetworkError as e:  # a timeout too
                if not retry:
                    raise
                sent = may_have_arrived(e)
                unconfirmed += sent
                what = type(e.__cause__ or e).__name__
                if (tries > len(WAITS) or unconfirmed > MAX_UNCONFIRMED
                        or time.monotonic() - started + WAITS[tries - 1] > HOLD_SECONDS):
                    logger.error("Reply given up after %d tries (%s)", tries, what)
                    raise
                wait = WAITS[tries - 1]
                logger.warning("Reply %s, try %d (%s); sending it again in %d s",
                               "not confirmed" if sent else "not sent", tries, what, wait)
                await asyncio.sleep(wait)
