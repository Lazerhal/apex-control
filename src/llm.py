"""Every model call APEX makes: through LiteLLM (infra/litellm), and logged in model_runs.

LiteLLM also reports each call to Langfuse (infra/langfuse), for charts. What goes in and what comes
out is not logged, only the task, model, tokens, time and cost. Work that is sensitive can only go
to a model on this PC: asking for another one is refused here.
"""
import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import httpx

from src.db.models import ModelRun

logger = logging.getLogger(__name__)

LITELLM_URL = "http://127.0.0.1:4000"  # as in infra/litellm/docker-compose.yml
MAX_ANSWER_TOKENS = 1024
CONNECT_TIMEOUT = 5
# Upper bound on how long a slow database can delay an answer
LOG_TIMEOUT_SECONDS = 5

# Reasoning models (qwen3) may put their thinking before the answer
_THINKING = re.compile(r"<think>.*?</think>", re.DOTALL)


@dataclass(frozen=True)
class Model:
    provider: str
    model: str            # what is behind the name in LiteLLM's config.yaml
    routing_class: str    # "1": free, on this PC. "1.5": cheap and hosted, non-sensitive work only
    on_this_pc: bool
    deadline: int         # seconds for the whole call, a little more than LiteLLM's own limit
    free: bool = False    # LiteLLM leaves a cost of 0 out, which then looks like an unknown one


# By the name LiteLLM knows them by. Keep in step with infra/litellm/app/config.yaml
MODELS = {
    "local": Model("local", "qwen3:14b", "1", on_this_pc=True, deadline=185, free=True),
    "nemotron": Model("nvidia", "nvidia/nemotron-3-ultra-550b-a55b", "1.5", on_this_pc=False,
                      deadline=125, free=True),
}


class ProviderError(Exception):
    """The model gave no answer. The message is safe to show and to store."""


def _clean(answer) -> str:
    if not isinstance(answer, str):
        raise ProviderError("the reply held no answer")
    # Thinking cut off by the token limit has no closing tag: none of it is answer
    answer = _THINKING.sub("", answer).split("<think>", 1)[0].strip()
    if not answer:
        raise ProviderError("the answer was empty")
    return answer


def _tokens(body: dict, name: str) -> int | None:
    usage = body.get("usage")
    count = usage.get(name) if isinstance(usage, dict) else None
    return count if type(count) is int and 0 <= count < 2**31 else None


def _cost(response: httpx.Response, free: bool) -> Decimal | None:
    """What the call cost, or None if LiteLLM does not say and the model is not a free one."""
    try:
        cost = Decimal(response.headers.get("x-litellm-response-cost", ""))
    except InvalidOperation:
        return Decimal(0) if free else None
    return cost if cost.is_finite() and 0 <= cost < 10_000 else None


async def _store(run: ModelRun, session_factory) -> None:
    async with session_factory() as session:
        session.add(run)
        await session.commit()


class RoutedModel:
    """One of MODELS, asked through LiteLLM."""

    def __init__(self, name: str, api_key: str, transport=None, session_factory=None):
        """transport is for tests. session_factory defaults to the app's sessions."""
        self.name, self.spec = name, MODELS[name]
        self.model = self.spec.model
        self.api_key = api_key.strip()
        self.transport, self.session_factory = transport, session_factory

    async def complete(self, system: str, user: str, *, task_type: str, sensitive: bool,
                       project_id: uuid.UUID | None = None,
                       fallback_reason: str | None = None) -> str:
        """The model's answer. fallback_reason: why an earlier model gave none, if one was asked."""
        if sensitive and not self.spec.on_this_pc:
            raise ValueError(f"sensitive work must not go to {self.name}")
        run = ModelRun(project_id=project_id, task_type=task_type, model=self.model,
                       provider=self.spec.provider, routing_class=self.spec.routing_class,
                       data_sensitivity="high" if sensitive else "low",
                       fallback_occurred=fallback_reason is not None,
                       fallback_reason=fallback_reason and fallback_reason[:200],
                       status="failed", error="cut off")  # until it turns out otherwise
        started = time.monotonic()
        try:
            answer = await self._ask(system, user, run)
            run.status, run.error = "ok", None
            return answer
        except ProviderError as e:
            run.error = str(e)[:200]
            raise
        finally:
            run.duration_ms = int((time.monotonic() - started) * 1000)
            if run.status == "ok" and run.input_tokens is None:
                logger.warning("LiteLLM gave no token count for %s", self.name)
            await self._log(run)

    async def _ask(self, system: str, user: str, run: ModelRun) -> str:
        if not self.api_key:
            raise ProviderError("LITELLM_APEX_KEY is not set")
        try:
            # httpx's timeouts are per read: this bounds the whole call
            async with asyncio.timeout(self.spec.deadline), httpx.AsyncClient(
                    transport=self.transport, trust_env=False,
                    timeout=httpx.Timeout(self.spec.deadline, connect=CONNECT_TIMEOUT)) as client:
                response = await client.post(
                    f"{LITELLM_URL}/v1/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={"model": self.name, "temperature": 0.2, "stream": False,
                          "max_tokens": MAX_ANSWER_TOKENS,
                          # What the call is called in Langfuse
                          "metadata": {"trace_name": run.task_type,
                                       "generation_name": run.task_type},
                          "messages": [{"role": "system", "content": system},
                                       {"role": "user", "content": user}]})
        except (httpx.TimeoutException, TimeoutError):
            raise ProviderError(f"{self.name} timed out") from None
        except httpx.HTTPError as e:
            raise ProviderError(f"LiteLLM could not be reached ({type(e).__name__})") from None
        except Exception as e:  # e.g. a bad URL or key setting
            raise ProviderError(f"{self.name} failed ({type(e).__name__})") from None
        if response.status_code == 429:
            raise ProviderError(f"{self.name} is rate limited (429)")
        if response.status_code >= 400:
            raise ProviderError(f"{self.name} returned {response.status_code}")
        try:
            body = response.json()
        except ValueError:
            raise ProviderError(f"{self.name} returned something other than JSON") from None
        if not isinstance(body, dict):
            raise ProviderError(f"{self.name} returned an unexpected reply")
        # Before the answer is looked at: an unusable answer was paid for too
        run.input_tokens = _tokens(body, "prompt_tokens")
        run.output_tokens = _tokens(body, "completion_tokens")
        run.cost_usd = _cost(response, self.spec.free)
        try:
            answer = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise ProviderError("the reply held no answer") from None
        return _clean(answer)

    async def _log(self, run: ModelRun) -> None:
        """Stores the run. Never raises: an answer is not lost because its log is."""
        try:
            factory = self.session_factory
            if factory is None:
                from src.db.session import AsyncSessionLocal as factory
            await asyncio.wait_for(_store(run, factory), timeout=LOG_TIMEOUT_SECONDS)
        except Exception:
            logger.exception("Failed to log a call to %s", self.name)
