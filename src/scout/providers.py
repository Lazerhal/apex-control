"""The models Scout can ask: NVIDIA's hosted API (OpenAI-compatible) and a local Ollama."""
import asyncio
import re
import time
from collections import deque

import httpx

NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
NVIDIA_MAX_PER_MINUTE = 30
NVIDIA_TIMEOUT = httpx.Timeout(120, connect=10)
LOCAL_TIMEOUT = httpx.Timeout(180, connect=5)
# The most a whole call may take, however the reply arrives
NVIDIA_DEADLINE_SECONDS = 120
LOCAL_DEADLINE_SECONDS = 180
# Room for the question and five pages: Ollama's default context would cut the prompt short
LOCAL_CONTEXT_TOKENS = 16384
MAX_ANSWER_TOKENS = 1024

# Reasoning models (qwen3) may put their thinking before the answer
_THINKING = re.compile(r"<think>.*?</think>", re.DOTALL)


class ProviderError(Exception):
    """The provider gave no answer. The message is safe to show and to store."""


class RateLimited(ProviderError):
    pass


class RateLimiter:
    """At most `limit` calls in any `window` seconds. Kept in memory, for this process only."""

    def __init__(self, limit: int, window: float = 60, clock=time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self._calls: deque = deque()

    def acquire(self) -> bool:
        """Records a call and returns True, or False if the limit is reached (nothing recorded)."""
        now = self.clock()
        while self._calls and self._calls[0] <= now - self.window:
            self._calls.popleft()
        if len(self._calls) >= self.limit:
            return False
        self._calls.append(now)
        return True


# One limit for every NVIDIA call this process makes
nvidia_limiter = RateLimiter(NVIDIA_MAX_PER_MINUTE)


def _clean(answer) -> str:
    if not isinstance(answer, str):
        raise ProviderError("the reply held no answer")
    # Thinking cut off by the token limit has no closing tag: none of it is answer
    answer = _THINKING.sub("", answer).split("<think>", 1)[0].strip()
    if not answer:
        raise ProviderError("the answer was empty")
    return answer


def _messages(system: str, user: str) -> list[dict]:
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


async def _post(client: httpx.AsyncClient, name: str, url: str, deadline: float, **kwargs) -> dict:
    try:
        # httpx's timeouts are per read: this bounds the whole call
        async with asyncio.timeout(deadline):
            res = await client.post(url, **kwargs)
    except (httpx.TimeoutException, TimeoutError):
        raise ProviderError(f"{name} timed out") from None
    except httpx.HTTPError as e:
        raise ProviderError(f"{name} could not be reached ({type(e).__name__})") from None
    except Exception as e:  # e.g. a bad URL setting: still a reason to try the next provider
        raise ProviderError(f"{name} failed ({type(e).__name__})") from None
    if res.status_code == 429:
        raise RateLimited(f"{name} is rate limited (429)")
    if res.status_code >= 400:
        raise ProviderError(f"{name} returned {res.status_code}")
    try:
        body = res.json()
    except ValueError:
        raise ProviderError(f"{name} returned something other than JSON") from None
    if not isinstance(body, dict):
        raise ProviderError(f"{name} returned an unexpected reply")
    return body


class NvidiaProvider:
    name = "nvidia"

    def __init__(self, api_key: str, model: str, transport=None, limiter: RateLimiter = None):
        self.api_key, self.model, self.transport = api_key, model, transport
        self.limiter = limiter or nvidia_limiter

    async def complete(self, system: str, user: str) -> str:
        if not self.limiter.acquire():
            raise RateLimited(f"over {self.limiter.limit} NVIDIA requests a minute")
        async with httpx.AsyncClient(transport=self.transport, timeout=NVIDIA_TIMEOUT) as client:
            body = await _post(
                client, self.name, f"{NVIDIA_BASE_URL}/chat/completions", NVIDIA_DEADLINE_SECONDS,
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={"model": self.model, "messages": _messages(system, user),
                      "temperature": 0.2, "max_tokens": MAX_ANSWER_TOKENS, "stream": False})
        try:
            return _clean(body["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError):
            raise ProviderError("nvidia: the reply held no answer") from None


class LocalProvider:
    """Ollama on this machine."""
    name = "local"

    def __init__(self, base_url: str, model: str, transport=None):
        self.base_url, self.model, self.transport = base_url.rstrip("/"), model, transport

    async def complete(self, system: str, user: str) -> str:
        async with httpx.AsyncClient(transport=self.transport, timeout=LOCAL_TIMEOUT) as client:
            body = await _post(
                client, self.name, f"{self.base_url}/api/chat", LOCAL_DEADLINE_SECONDS,
                json={"model": self.model, "messages": _messages(system, user), "stream": False,
                      "think": False,
                      "options": {"temperature": 0.2, "num_ctx": LOCAL_CONTEXT_TOKENS,
                                  "num_predict": MAX_ANSWER_TOKENS}})
        message = body.get("message")
        return _clean(message.get("content") if isinstance(message, dict) else None)
