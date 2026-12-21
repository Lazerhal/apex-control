"""Hermes, the local assistant (infra/hermes): one conversation with the owner, held through Austin.

Hermes keeps the conversation itself. Each question waits for its turn on the GPU (src/gpu_broker.py)
as an interactive job, ahead of batch work. APEX only remembers which one is current, in a small file so
that a restart doesn't lose it. Each question is logged in model_runs, without what was said.
"""
import asyncio
import contextlib
import logging
import os
import re
import time
from decimal import Decimal
from pathlib import Path

import httpx

from src import gpu_broker
from src.db.models import ModelRun
from src.model_log import count, log_run

logger = logging.getLogger(__name__)

HERMES_URL = "http://127.0.0.1:8642"  # as in infra/hermes/docker-compose.yml
MODEL = "gpt-oss:20b"                 # what "agent" is in infra/litellm/app/config.yaml
CONNECT_TIMEOUT = 5
# For one answer. A model that hangs is given up on earlier: LiteLLM cuts it off after 2 minutes and
# Hermes asks at most twice. That matters as Hermes works on when its caller has left
ANSWER_SECONDS = 300
# How long a question waits for the GPU: longer than one call to "local" (185 seconds), the longest
# a batch job holds the GPU while another model waits to load
GPU_WAIT_SECONDS = 240
# How long a question waits for the one before it: that one's wait for the GPU and its answer
QUEUE_SECONDS = GPU_WAIT_SECONDS + ANSWER_SECONDS
SESSION_FILE = Path.home() / ".local/state/apex/hermes-session"
_SESSION_ID = re.compile(r"[A-Za-z0-9_.:-]{1,200}")


class HermesError(Exception):
    """Hermes gave no answer. The message is safe to show and to store."""


class _NoSuchSession(Exception):
    """Hermes no longer has the conversation: it was deleted, or its data was."""


def _session_id(value) -> str:
    """The id, if it is safe to put in a URL."""
    if not isinstance(value, str) or not _SESSION_ID.fullmatch(value) or set(value) <= {"."}:
        raise HermesError("Hermes returned an unexpected reply")
    return value


class Hermes:
    def __init__(self, api_key: str, session_file: Path | None = None, transport=None,
                 session_factory=None, broker: gpu_broker.GpuBroker | None = None):
        """transport is for tests. session_factory defaults to the app's database sessions. broker
        defaults to this process's GPU broker."""
        self.api_key = api_key.strip()
        self.broker = broker
        self.session_file = session_file or SESSION_FILE
        self.transport, self.session_factory = transport, session_factory
        self.turn = asyncio.Lock()  # one question at a time: each builds on the answer before it

    def _current(self) -> str | None:
        try:
            return _session_id(self.session_file.read_text().strip())
        except (FileNotFoundError, HermesError, UnicodeDecodeError):
            return None

    def _remember(self, session_id: str) -> None:
        self.session_file.parent.mkdir(parents=True, exist_ok=True)
        new = self.session_file.with_name(self.session_file.name + ".new")
        new.write_text(session_id)
        os.replace(new, self.session_file)

    @contextlib.asynccontextmanager
    async def _in_turn(self):
        try:
            async with asyncio.timeout(QUEUE_SECONDS):
                await self.turn.acquire()
        except TimeoutError:
            raise HermesError("Hermes is still busy with earlier messages") from None
        try:
            yield
        finally:
            self.turn.release()

    async def forget(self) -> None:
        """The next question starts a new conversation. Questions asked before this still belong to
        the old one, so it waits for them. Hermes deletes the old one in time."""
        async with self._in_turn():
            self.session_file.unlink(missing_ok=True)

    async def ask(self, message: str) -> str:
        """Hermes's answer, in the current conversation or a new one if there is none."""
        if not self.api_key:
            raise HermesError("HERMES_API_KEY is not set")
        async with self._in_turn():
            return await self._logged(message)

    async def _logged(self, message: str) -> str:
        run = ModelRun(task_type="hermes.chat", model=MODEL, provider="local", routing_class="1",
                       data_sensitivity="high", cost_usd=Decimal(0),
                       status="failed", error="cut off")  # until it turns out otherwise
        started = time.monotonic()
        try:
            broker = self.broker or gpu_broker.get_broker()
            try:
                async with broker.job(MODEL, gpu_broker.INTERACTIVE, "hermes.chat",
                                      GPU_WAIT_SECONDS):
                    started = time.monotonic()  # the time on the model, not in the queue
                    answer = await self._connected(message, run)
            except gpu_broker.GpuUnavailable as e:
                raise HermesError(f"Hermes can't answer now: {e}") from None
            run.status, run.error = "ok", None
            return answer
        except HermesError as e:
            run.error = str(e)[:200]
            raise
        finally:
            run.duration_ms = int((time.monotonic() - started) * 1000)
            await log_run(run, self.session_factory)

    async def _connected(self, message: str, run: ModelRun) -> str:
        try:
            async with asyncio.timeout(ANSWER_SECONDS), httpx.AsyncClient(
                    base_url=HERMES_URL, transport=self.transport, trust_env=False,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    timeout=httpx.Timeout(ANSWER_SECONDS, connect=CONNECT_TIMEOUT)) as client:
                return await self._answer(client, message, run)
        except HermesError:
            raise
        except (httpx.TimeoutException, TimeoutError):
            raise HermesError("Hermes took too long") from None
        except httpx.HTTPError as e:
            raise HermesError(f"Hermes could not be reached ({type(e).__name__})") from None
        except Exception as e:  # e.g. a bad key setting. Only the type: the message could hold it
            raise HermesError(f"asking Hermes failed ({type(e).__name__})") from None

    async def _answer(self, client: httpx.AsyncClient, message: str, run: ModelRun) -> str:
        session_id = self._current()
        if session_id:
            try:
                return await self._chat(client, session_id, message, run)
            except _NoSuchSession:
                logger.info("Hermes no longer has the conversation: starting a new one")
        try:
            body = await self._post(client, "/api/sessions", {})
            session = body.get("session")
            session_id = _session_id(session.get("id") if isinstance(session, dict) else None)
            self._remember(session_id)
            return await self._chat(client, session_id, message, run)
        except _NoSuchSession:
            raise HermesError("Hermes could not start a conversation (404)") from None

    async def _chat(self, client, session_id: str, message: str, run: ModelRun) -> str:
        body = await self._post(client, f"/api/sessions/{session_id}/chat", {"message": message})
        usage = body.get("usage")
        if isinstance(usage, dict):
            run.input_tokens = count(usage.get("input_tokens"))
            run.output_tokens = count(usage.get("output_tokens"))
        # Hermes goes on under another id once it has summarized a long conversation
        if body.get("session_id") not in (None, session_id):
            new_id = _session_id(body["session_id"])
            try:
                self._remember(new_id)
            except OSError as e:  # the answer is there: don't lose it over this
                logger.error("Could not save Hermes's conversation id (%s)", type(e).__name__)
        if body.get("status") != "completed":
            raise HermesError("Hermes could not finish its answer")
        content = body["message"].get("content") if isinstance(body.get("message"), dict) else None
        if not isinstance(content, str) or not content.strip():
            raise HermesError("Hermes gave an empty answer")
        # A lone surrogate can't be sent on
        return content.strip().encode("utf-8", "replace").decode("utf-8")

    async def _post(self, client, path: str, data: dict) -> dict:
        response = await client.post(path, json=data)
        if response.status_code == 401:
            raise HermesError("Hermes refused HERMES_API_KEY")
        if response.status_code == 404:
            raise _NoSuchSession
        if response.status_code == 429:
            raise HermesError("Hermes is busy (429)")
        if response.status_code >= 400:
            raise HermesError(f"Hermes returned {response.status_code}")
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise HermesError("Hermes returned an unexpected reply")
        return body
