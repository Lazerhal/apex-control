"""What the agent sends to APEX, with its own key (APEX_MORPHEUS_KEY, sent as X-Bot-Auth). That
key opens only these two routes: APEX refuses it everywhere else.

    POST /api/machine/readings     the readings, about once a minute
    PUT  /api/gpu/holds/morpheus   the gaming hold, while a game runs
"""
import http.client
import io
import json
import socket
import threading
import urllib.error
import urllib.request
from urllib.parse import urlsplit

# Each read waits at most TIMEOUT; the whole call, connect to last byte, at most DEADLINE. A
# socket timeout alone resets on every read, so an answer that trickles in could last forever
TIMEOUT = 10
DEADLINE = 10
MAX_ANSWER = 1024 * 1024


class ApexError(Exception):
    pass


def _cut(conn: http.client.HTTPConnection, kept: list) -> None:
    # The socket kept when it connected: with "Connection: close", getresponse() hands the
    # socket to the answer and clears conn.sock, so conn.sock alone may be gone mid-read
    sock = conn.sock or (kept[0] if kept else None)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)  # wakes a read blocked in another thread
        except OSError:
            pass


def bounded_open(request: urllib.request.Request, timeout: float):
    """urlopen, but over in DEADLINE seconds whatever the server does. Returns the answer's
    body; raises HTTPError for a status of 400 or more, OSError when cut off."""
    parts = urlsplit(request.full_url)
    kind = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = kind(parts.hostname, parts.port, timeout=timeout)
    kept: list = []
    timer = threading.Timer(DEADLINE, _cut, args=(conn, kept))
    timer.daemon = True
    timer.start()
    try:
        conn.connect()
        kept.append(conn.sock)
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        conn.request(request.get_method(), path, body=request.data,
                     headers=dict(request.header_items()))
        res = conn.getresponse()
        data = res.read(MAX_ANSWER)
        status, reason, headers = res.status, res.reason, res.headers
    except http.client.HTTPException as e:
        raise OSError(f"cut off ({type(e).__name__})") from None
    finally:
        timer.cancel()
        conn.close()
    if status >= 400:
        raise urllib.error.HTTPError(request.full_url, status, reason, headers, io.BytesIO(data))
    return io.BytesIO(data)


class Apex:
    def __init__(self, url: str, key: str, opener=bounded_open):
        self.url, self._key, self._open = url.rstrip("/"), key, opener

    def __repr__(self) -> str:
        return f"Apex({self.url!r})"

    def _send(self, method: str, path: str, body: dict) -> dict:
        request = urllib.request.Request(
            self.url + path, method=method, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "X-Bot-Auth": self._key,
                     "User-Agent": "apex-morpheus"})
        try:
            with self._open(request, timeout=TIMEOUT) as res:
                return json.loads(res.read(1024 * 1024) or b"{}")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = str(json.loads(e.read(2000)).get("detail", ""))[:200]
            except (ValueError, AttributeError, OSError):
                pass
            raise ApexError(f"APEX answered {e.code} to {method} {path}"
                            + (f": {detail}" if detail else "")) from None
        except (OSError, ValueError) as e:
            raise ApexError(f"APEX did not answer at {self.url} ({type(e).__name__})") from None

    def send_readings(self, readings: list[tuple[str, float]]) -> int:
        """Leaves taken_at out: APEX stamps them when they arrive, so the two clocks never have to
        agree. Returns how many APEX stored."""
        body = {"source": "windows",
                "readings": [{"sensor": name, "value": value} for name, value in readings]}
        return int(self._send("POST", "/api/machine/readings", body).get("stored", 0))

    def hold_gpu(self, game: str, minutes: int) -> None:
        self._send("PUT", "/api/gpu/holds/morpheus",
                   {"level": "gaming", "minutes": minutes, "reason": f"{game} is running"[:200]})
