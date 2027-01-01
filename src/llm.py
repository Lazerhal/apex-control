"""APEX's own model calls: through LiteLLM (infra/litellm), and logged in model_runs.

LiteLLM also reports each call to Langfuse (infra/langfuse), for charts. What goes in and what comes
out is not logged, only the task, model, tokens, time and cost. Work that is sensitive can only go
to a model on this PC: asking for another one is refused here. A model on this PC is asked only once
the GPU broker (src/gpu_broker.py) gives the call its turn.
"""
import asyncio
import contextlib
import logging
import math
import re
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import httpx

from src import gpu_broker
from src.db.models import ModelRun
from src.model_log import count, log_run

logger = logging.getLogger(__name__)

LITELLM_URL = "http://127.0.0.1:4000"  # as in infra/litellm/docker-compose.yml
MAX_ANSWER_TOKENS = 1024
CONNECT_TIMEOUT = 5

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
    sees: bool = False    # takes a picture with the question


# By the name LiteLLM knows them by. Keep in step with infra/litellm/app/config.yaml
MODELS = {
    "local": Model("local", "qwen3:14b", "1", on_this_pc=True, deadline=185, free=True),
    # Reads pictures (src/vision.py)
    "vision": Model("local", "qwen3-vl:8b-instruct", "1", on_this_pc=True, deadline=185, free=True,
                    sees=True),
    "nemotron": Model("nvidia", "nvidia/nemotron-3-ultra-550b-a55b", "1.5", on_this_pc=False,
                      deadline=125, free=True),
}
# Models that turn a text into a vector rather than answer it (EmbeddingModel). On this PC only
EMBEDDING_MODELS = {
    "embed": Model("local", "qwen3-embedding:0.6b", "1", on_this_pc=True, deadline=65, free=True),
}


class ProviderError(Exception):
    """The model gave no answer. The message is safe to show and to store."""


class GpuHeldError(ProviderError):
    """A hold on the GPU (/gpu) kept a call that was made with gpu_stop_on_hold."""


class GpuBusyError(ProviderError):
    """The call got no turn on the GPU in its wait (other work, or a hold): the model was never
    asked."""


def _clean(answer, shaped: bool = False) -> str:
    """The answer without the model's thinking. shaped: it follows a schema, so only thinking before
    it is taken out: a <think> further on is a word in the answer (read from a picture, say)."""
    if not isinstance(answer, str):
        raise ProviderError("the reply held no answer")
    if shaped:
        answer = answer.strip()
        if answer.startswith("<think>"):
            thinking = _THINKING.match(answer)
            answer = answer[thinking.end():].strip() if thinking else ""
    else:
        # Thinking cut off by the token limit has no closing tag: none of it is answer
        answer = _THINKING.sub("", answer).split("<think>", 1)[0].strip()
    if not answer:
        raise ProviderError("the answer was empty")
    return answer


def _tokens(body: dict, name: str) -> int | None:
    usage = body.get("usage")
    return count(usage.get(name)) if isinstance(usage, dict) else None


def _cost(response: httpx.Response, free: bool) -> Decimal | None:
    """What the call cost, or None if LiteLLM does not say and the model is not a free one."""
    try:
        cost = Decimal(response.headers.get("x-litellm-response-cost", ""))
    except InvalidOperation:
        return Decimal(0) if free else None
    return cost if cost.is_finite() and 0 <= cost < 10_000 else None


class _Routed:
    """A model asked through LiteLLM: its turn on the GPU, the call and its log."""
    models: dict[str, Model]

    def __init__(self, name: str, api_key: str, transport=None, session_factory=None,
                 gpu_kind: str = gpu_broker.BATCH, gpu_wait: float | None = None,
                 broker: gpu_broker.GpuBroker | None = None, gpu_stop_on_hold: bool = False):
        """transport is for tests. session_factory defaults to the app's sessions.

        gpu_kind: for a model on this PC, "interactive" when someone waits on the answer, else
        "batch". gpu_wait: how long a call may wait for its turn (the broker's default if None).
        gpu_stop_on_hold: fail at once with GpuHeldError while a hold keeps the call, rather than
        wait for it to end. broker defaults to this process's."""
        if gpu_kind not in gpu_broker.KINDS:
            raise ValueError(f"gpu_kind must be one of {gpu_broker.KINDS}")
        self.name, self.spec = name, self.models[name]
        self.model = self.spec.model
        self.api_key = api_key.strip()
        self.transport, self.session_factory = transport, session_factory
        self.gpu_kind, self.gpu_wait, self.broker = gpu_kind, gpu_wait, broker
        self.gpu_stop_on_hold = gpu_stop_on_hold

    def _gpu_turn(self, task_type: str, wait: float | None):
        if not self.spec.on_this_pc:
            return contextlib.nullcontext()
        broker = self.broker or gpu_broker.get_broker()
        return broker.job(self.model, self.gpu_kind, task_type,
                          self.gpu_wait if wait is None else wait,
                          stop_on_hold=self.gpu_stop_on_hold)

    async def _logged(self, call, *, task_type: str, sensitive: bool,
                      project_id: uuid.UUID | None = None, fallback_reason: str | None = None,
                      gpu_wait: float | None = None):
        """What call(run) gives, asked on the model's turn and logged in model_runs."""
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
            try:
                async with self._gpu_turn(task_type, gpu_wait):
                    started = time.monotonic()  # the time on the model, not in the queue
                    answer = await call(run)
            except gpu_broker.GpuHeldNow as e:
                raise GpuHeldError(str(e)) from None
            except gpu_broker.GpuUnavailable as e:
                raise GpuBusyError(str(e)) from None
            run.status, run.error = "ok", None
            return answer
        except ProviderError as e:
            run.error = str(e)[:200]
            raise
        finally:
            run.duration_ms = int((time.monotonic() - started) * 1000)
            if run.status == "ok" and run.input_tokens is None:
                logger.warning("LiteLLM gave no token count for %s", self.name)
            await log_run(run, self.session_factory)

    async def _post(self, path: str, payload: dict, run: ModelRun) -> dict:
        """LiteLLM's reply to the payload, with its tokens and cost put in the run."""
        if not self.api_key:
            raise ProviderError("LITELLM_APEX_KEY is not set")
        try:
            # httpx's timeouts are per read: this bounds the whole call
            async with asyncio.timeout(self.spec.deadline), httpx.AsyncClient(
                    transport=self.transport, trust_env=False,
                    timeout=httpx.Timeout(self.spec.deadline, connect=CONNECT_TIMEOUT)) as client:
                response = await client.post(
                    f"{LITELLM_URL}{path}",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={"model": self.name,
                          # What the call is called in Langfuse
                          "metadata": {"trace_name": run.task_type,
                                       "generation_name": run.task_type},
                          **payload})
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
        return body


class RoutedModel(_Routed):
    """One of MODELS, asked a question."""
    models = MODELS

    def __init__(self, name: str, api_key: str, transport=None, session_factory=None,
                 max_tokens: int = MAX_ANSWER_TOKENS, **options):
        """options: the GPU's, as in _Routed."""
        super().__init__(name, api_key, transport, session_factory, **options)
        self.max_tokens = max_tokens

    async def complete(self, system: str, user: str, *, task_type: str, sensitive: bool,
                       project_id: uuid.UUID | None = None,
                       fallback_reason: str | None = None, gpu_wait: float | None = None,
                       picture: str | None = None, schema: dict | None = None,
                       whole: bool = False) -> str:
        """The model's answer. fallback_reason: why an earlier model gave none, if one was asked.
        gpu_wait: for this call, how long it may wait for its turn on the GPU. picture: one to ask
        about, as a data: URL; always taken as private. schema: a JSON schema the answer follows.
        whole: an answer that the token limit cut off, or may have, is an error: for where part of
        one is no use."""
        if picture is not None and self.spec.on_this_pc and not self.spec.sees:
            raise ValueError(f"{self.name} can't read a picture")
        question = user if picture is None else [
            {"type": "text", "text": user}, {"type": "image_url", "image_url": {"url": picture}}]
        shape = {} if schema is None else {"response_format": {
            "type": "json_schema", "json_schema": {"name": "answer", "schema": schema}}}

        async def ask(run: ModelRun) -> str:
            body = await self._post("/v1/chat/completions", {
                "temperature": 0.2, "stream": False, "max_tokens": self.max_tokens,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": question}], **shape}, run)
            try:
                answer = body["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError):
                raise ProviderError("the reply held no answer") from None
            # The tokens are counted too: LiteLLM can say "stop" for an answer Ollama cut off
            if whole and (body["choices"][0].get("finish_reason") != "stop"
                          or (run.output_tokens or 0) >= self.max_tokens):
                raise ProviderError("the answer was cut off at the token limit, or may have been")
            return _clean(answer, shaped=schema is not None)
        # A picture is private whatever the caller says: _logged refuses a model outside this PC
        return await self._logged(ask, task_type=task_type,
                                  sensitive=sensitive or picture is not None,
                                  project_id=project_id, fallback_reason=fallback_reason,
                                  gpu_wait=gpu_wait)


def _vectors(body: dict, wanted: int, dimensions: int) -> list[list[float]]:
    """The reply's vectors in the order of the texts, or ProviderError: a missing, short or
    non-finite one must never be stored as if it meant something."""
    try:
        found = {row["index"]: row["embedding"] for row in body["data"]}
        vectors = [[float(x) for x in found[i]] for i in range(wanted)]
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ProviderError("the reply held no usable vectors") from None
    if len(body["data"]) != wanted or any(
            len(v) != dimensions or not all(math.isfinite(x) for x in v) or not any(v)
            for v in vectors):
        raise ProviderError("the reply held no usable vectors")
    return vectors


class EmbeddingModel(_Routed):
    """One of EMBEDDING_MODELS: texts in, one vector each out."""
    models = EMBEDDING_MODELS

    async def embed(self, texts: list[str], dimensions: int, *, task_type: str,
                    gpu_wait: float | None = None) -> list[list[float]]:
        """A vector of this many numbers for each text, in their order."""
        async def ask(run: ModelRun) -> list[list[float]]:
            body = await self._post("/v1/embeddings", {"input": texts}, run)
            return _vectors(body, len(texts), dimensions)
        return await self._logged(ask, task_type=task_type, sensitive=True, gpu_wait=gpu_wait)
