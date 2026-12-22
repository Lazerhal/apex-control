"""What the agent sends to APEX, with its own key (APEX_MORPHEUS_KEY, sent as X-Bot-Auth). That
key opens only these two routes: APEX refuses it everywhere else.

    POST /api/machine/readings     the readings, about once a minute
    PUT  /api/gpu/holds/morpheus   the gaming hold, while a game runs
"""
import json
import urllib.error
import urllib.request

TIMEOUT = 10


class ApexError(Exception):
    pass


class Apex:
    def __init__(self, url: str, key: str, opener=urllib.request.urlopen):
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
