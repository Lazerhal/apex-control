"""Limits failed logins per client address. Kept in memory: a restart clears it."""
import ipaddress
import math
import time
from collections import deque

from fastapi import Request

MAX_FAILURES = 5
WINDOW_SECONDS = 15 * 60


class FailureLimiter:
    def __init__(self, limit: int = MAX_FAILURES, window: float = WINDOW_SECONDS,
                 clock=time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self._failures: dict[str, deque] = {}

    def retry_after(self, key: str) -> int:
        """Seconds until this key may try again; 0 if it may now."""
        times = self._recent(key)
        if len(times) < self.limit:
            return 0
        return max(1, math.ceil(times[0] + self.window - self.clock()))

    def record_failure(self, key: str) -> None:
        for other in list(self._failures):  # forget addresses with nothing recent
            self._recent(other)
        self._failures.setdefault(key, deque()).append(self.clock())

    def reset(self) -> None:
        self._failures.clear()

    def _recent(self, key: str) -> deque:
        times = self._failures.get(key)
        if times is None:
            return deque()
        while times and times[0] <= self.clock() - self.window:
            times.popleft()
        if not times:
            del self._failures[key]
        return times


def _address(value: str) -> str | None:
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


def client_ip(request: Request) -> str:
    """The caller's address.

    Behind the tunnel and the dashboard proxy the connection comes from this machine, so the
    forwarded address is used then: CF-Connecting-IP, else X-Forwarded-For. Both are ignored
    on any other connection, where anyone could have written them.

    X-Forwarded-For lists the client first and every proxy after it appends the address it saw,
    so only the last entry (added by the nearest proxy) can be trusted; earlier ones may be
    forged by the client.
    """
    peer = request.client.host if request.client else "unknown"
    try:
        if not ipaddress.ip_address(peer).is_loopback:
            return peer
    except ValueError:
        return peer
    address = _address(request.headers.get("cf-connecting-ip", ""))
    if address:
        return address
    forwarded = request.headers.get("x-forwarded-for", "")
    address = _address(forwarded.rsplit(",", 1)[-1]) if forwarded else None
    return address or peer


login_limiter = FailureLimiter()
