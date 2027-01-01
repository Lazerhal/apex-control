"""Model calls through a fake LiteLLM, and what is logged about them."""
import asyncio
import json
import uuid
from dataclasses import replace
from decimal import Decimal

import httpx
import pytest
import yaml

from src.gpu_backlog.bench import LocalModel
from src.gpu_backlog.claude import ClaudeModel
from src.llm import EMBEDDING_MODELS, MODELS, EmbeddingModel, ProviderError, RoutedModel
from tests.conftest import ROOT

KEY = "sk-key-123"
ANSWER = {"choices": [{"message": {"content": "<think>hmm</think>\nAnswer [1]."}}],
          "usage": {"prompt_tokens": 120, "completion_tokens": 30}}
COST = {"x-litellm-response-cost": "0.00123"}


def model(answer, name="local", **options):
    """One of the models, with a fake LiteLLM that gives this answer (or raises it)."""
    requests = []

    def handler(request):
        requests.append(request)
        if isinstance(answer, Exception):
            raise answer
        return answer
    made = RoutedModel(name, options.pop("key", KEY), httpx.MockTransport(handler), **options)
    made.requests = requests
    return made


def ask(llm, **options):
    return llm.complete("the system prompt", "the question",
                        **{"task_type": "test", "sensitive": False, **options})


async def test_a_call_and_its_log(db, project):
    llm = model(httpx.Response(200, json=ANSWER, headers=COST), "nemotron")
    assert await ask(llm, project_id=uuid.UUID(project["id"])) == "Answer [1]."
    (request,) = llm.requests
    assert str(request.url) == "http://127.0.0.1:4000/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    body = json.loads(request.content)
    assert body["model"] == "nemotron" and "tools" not in body
    assert body["metadata"] == {"trace_name": "test", "generation_name": "test"}
    assert body["messages"] == [{"role": "system", "content": "the system prompt"},
                                {"role": "user", "content": "the question"}]

    (row,) = await db.fetch("select * from model_runs")
    assert {name: row[name] for name in (
        "task_type", "provider", "model", "routing_class", "input_tokens", "output_tokens",
        "cost_usd", "data_sensitivity", "fallback_occurred", "fallback_reason", "status", "error")
    } == {"task_type": "test", "provider": "nvidia", "model": "nvidia/nemotron-3-ultra-550b-a55b",
          "routing_class": "1.5", "input_tokens": 120, "output_tokens": 30,
          "cost_usd": Decimal("0.00123"), "data_sensitivity": "low", "fallback_occurred": False,
          "fallback_reason": None, "status": "ok", "error": None}
    assert str(row["project_id"]) == project["id"] and row["duration_ms"] >= 0
    logged = str(dict(row))
    assert "the question" not in logged and "Answer" not in logged


async def test_a_fallback_for_private_work(db):
    llm = model(httpx.Response(200, json=ANSWER))
    await ask(llm, sensitive=True, fallback_reason="x" * 300)
    (row,) = await db.fetch("select * from model_runs")
    assert (row["provider"], row["routing_class"], row["data_sensitivity"]) == ("local", "1", "high")
    assert row["fallback_occurred"] and row["fallback_reason"] == "x" * 200


async def test_sensitive_work_never_leaves_this_pc(db):
    for name, spec in MODELS.items():
        llm = model(httpx.Response(200, json=ANSWER), name)
        if spec.on_this_pc:
            assert await ask(llm, sensitive=True) == "Answer [1]."
        else:
            with pytest.raises(ValueError, match="sensitive"):
                await ask(llm, sensitive=True)
            assert llm.requests == []


async def test_a_picture_only_goes_to_a_model_on_this_pc_that_can_see(db):
    picture, schema = "data:image/png;base64,AAAA", {"type": "object"}
    llm = model(httpx.Response(200, json=ANSWER), "vision")
    assert await ask(llm, picture=picture, schema=schema) == "Answer [1]."
    body = json.loads(llm.requests[0].content)
    assert body["messages"][1]["content"] == [
        {"type": "text", "text": "the question"},
        {"type": "image_url", "image_url": {"url": picture}}]
    assert body["response_format"] == {
        "type": "json_schema", "json_schema": {"name": "answer", "schema": schema}}
    # Logged as private even when the caller forgot to say so
    assert await db.fetchval("select data_sensitivity from model_runs") == "high"
    for name, error in (("nemotron", "sensitive work must not go"), ("local", "can't read a picture")):
        llm = model(httpx.Response(200, json=ANSWER), name)
        with pytest.raises(ValueError, match=error):
            await ask(llm, picture=picture)
        assert llm.requests == []


@pytest.mark.parametrize("content, answer", [
    ('<think>a {b}</think>\n{"text": "x"}', '{"text": "x"}'),
    # Words read from a picture, not the model's own thinking
    ('{"text": "<think> on a screen"}', '{"text": "<think> on a screen"}'),
    ('{"text": "<think>a</think>b"}', '{"text": "<think>a</think>b"}')])
async def test_thinking_is_only_cut_before_a_shaped_answer(db, content, answer):
    llm = model(httpx.Response(200, json={"choices": [{"message": {"content": content}}]}))
    assert await ask(llm, schema={"type": "object"}) == answer


async def test_a_shaped_answer_cut_off_while_thinking_is_no_answer(db):
    content = '<think>maybe {"text": "a draft"} but'
    llm = model(httpx.Response(200, json={"choices": [{"message": {"content": content}}]}))
    with pytest.raises(ProviderError, match="the answer was empty"):
        await ask(llm, schema={"type": "object"})


@pytest.mark.parametrize("answer, error", [
    (httpx.Response(429), "local is rate limited (429)"),
    (httpx.Response(401, text=f"bad key {KEY}"), "local returned 401"),
    (httpx.Response(200, text="<html>"), "local returned something other than JSON"),
    (httpx.Response(200, json=[1]), "local returned an unexpected reply"),
    (httpx.Response(200, json={"choices": []}), "the reply held no answer"),
    (httpx.Response(200, json={"choices": [{"message": {"content": None}}]}),
     "the reply held no answer"),
    (httpx.ConnectError("refused"), "LiteLLM could not be reached (ConnectError)"),
    (httpx.UnsupportedProtocol("bad url"), "LiteLLM could not be reached (UnsupportedProtocol)"),
    (httpx.ReadTimeout("slow"), "local timed out"),
    (RuntimeError("bug"), "local failed (RuntimeError)")])
async def test_failed_calls_are_logged_too(db, answer, error):
    with pytest.raises(ProviderError) as raised:
        await ask(model(answer))
    assert str(raised.value) == error
    (row,) = await db.fetch("select status, error from model_runs")
    assert (row["status"], row["error"]) == ("failed", error)


async def test_an_answer_cut_at_the_token_limit_is_an_error_only_when_it_must_be_whole(db):
    cut = httpx.Response(200, json={"choices": [{"message": {"content": "Half an"},
                                                 "finish_reason": "length"}]})
    assert await ask(model(cut)) == "Half an"
    with pytest.raises(ProviderError, match="cut off at the token limit"):
        await ask(model(cut), whole=True)
    done = httpx.Response(200, json={"choices": [{"message": {"content": "All"}, "finish_reason": "stop"}]})
    assert await ask(model(done), whole=True) == "All"
    assert [r["status"] for r in await db.fetch("select status from model_runs order by created_at")] == [
        "ok", "failed", "ok"]


@pytest.mark.parametrize("reason, tokens, cut", [
    ("stop", 99, False), ("stop", None, False),
    ("stop", 100, True),  # "stop" all the same, though it used up every token it had
    ("length", 99, True), (None, 99, True), ("content_filter", 5, True)])
async def test_an_answer_counts_as_whole_only_when_the_model_stopped_by_itself(db, reason, tokens, cut):
    def answer() -> RoutedModel:
        llm = model(httpx.Response(200, json={
            "choices": [{"message": {"content": "Text"}, "finish_reason": reason}],
            "usage": {"prompt_tokens": 5, "completion_tokens": tokens}}))
        llm.max_tokens = 100
        return llm
    assert await ask(answer()) == "Text"
    if cut:
        with pytest.raises(ProviderError, match="cut off at the token limit"):
            await ask(answer(), whole=True)
    else:
        assert await ask(answer(), whole=True) == "Text"


async def test_a_call_that_is_cut_off_is_no_success(db):
    asked = asyncio.Event()

    async def never(request):
        asked.set()
        await asyncio.sleep(60)
    call = asyncio.create_task(ask(RoutedModel("local", KEY, httpx.MockTransport(never))))
    await asked.wait()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    (row,) = await db.fetch("select status, error from model_runs")
    assert (row["status"], row["error"]) == ("failed", "cut off")


async def test_an_unusable_answer_still_counts_its_tokens(db):
    cut_off = {**ANSWER, "choices": [{"message": {"content": "<think>cut off"}}]}
    with pytest.raises(ProviderError, match="empty"):
        await ask(model(httpx.Response(200, json=cut_off, headers=COST)))
    (row,) = await db.fetch("select * from model_runs")
    assert (row["status"], row["output_tokens"], row["cost_usd"]) == ("failed", 30, Decimal("0.00123"))


@pytest.mark.parametrize("key", ["", "  "])
async def test_without_a_key_nothing_is_sent(db, key):
    llm = model(httpx.Response(200, json=ANSWER), key=key)
    with pytest.raises(ProviderError, match="LITELLM_APEX_KEY is not set"):
        await ask(llm)
    assert llm.requests == []


@pytest.mark.parametrize("cost", ["nan", "-1", "1e99"])
@pytest.mark.parametrize("usage", [None, {"prompt_tokens": "many", "completion_tokens": -1}])
async def test_odd_numbers_are_left_out(db, cost, usage):
    answer = httpx.Response(200, json={**ANSWER, "usage": usage},
                            headers={"x-litellm-response-cost": cost})
    assert await ask(model(answer)) == "Answer [1]."
    (row,) = await db.fetch("select * from model_runs")
    assert (row["status"], row["input_tokens"], row["output_tokens"], row["cost_usd"]) == (
        "ok", None, None, None)


@pytest.mark.parametrize("headers", [{}, {"x-litellm-response-cost": ""}])
@pytest.mark.parametrize("free, cost", [(True, 0), (False, None)])
async def test_no_cost_means_0_only_for_a_free_model(db, headers, free, cost):
    llm = model(httpx.Response(200, json=ANSWER, headers=headers))
    llm.spec = replace(llm.spec, free=free)
    await ask(llm)
    assert await db.fetchval("select cost_usd from model_runs") == cost


async def test_an_answer_outlives_a_broken_log(caplog):
    def no_database():
        raise OSError("down")
    llm = model(httpx.Response(200, json=ANSWER), session_factory=no_database)
    assert await ask(llm) == "Answer [1]."
    assert "Failed to log a call to qwen3:14b" in caplog.text and "the question" not in caplog.text


def embedder(answer, **options):
    requests = []

    def handler(request):
        requests.append(request)
        return answer
    made = EmbeddingModel("embed", KEY, httpx.MockTransport(handler), **options)
    made.requests = requests
    return made


def vectors(*rows):
    return {"data": [{"index": i, "embedding": v} for i, v in rows], "usage": {"prompt_tokens": 7}}


async def test_vectors_come_in_the_order_of_the_texts(db):
    llm = embedder(httpx.Response(200, json=vectors((1, [0, 1]), (0, [0.5, 0.5]))))
    assert await llm.embed(["first secret", "second"], 2, task_type="t") == [[0.5, 0.5], [0, 1]]
    (request,) = llm.requests
    assert str(request.url) == "http://127.0.0.1:4000/v1/embeddings"
    assert json.loads(request.content) == {
        "model": "embed", "input": ["first secret", "second"],
        "metadata": {"trace_name": "t", "generation_name": "t"}}
    (row,) = await db.fetch("select * from model_runs")
    assert (row["model"], row["provider"], row["data_sensitivity"], row["input_tokens"],
            row["cost_usd"], row["status"]) == ("qwen3-embedding:0.6b", "local", "high", 7, 0, "ok")
    assert "secret" not in str(dict(row))


@pytest.mark.parametrize("body", [
    {}, {"data": None}, {"data": ["x"]}, vectors((0, [1, 0])), vectors((0, [1, 0]), (0, [1, 0])),
    vectors((0, [1, 0]), (1, [1])), vectors((0, [1, 0]), (1, [0, 0])),
    vectors((0, [1, 0]), (1, [1, "NaN"])), vectors((0, [1, 0]), (1, None)),
    vectors((0, [1, 0]), (1, [1, 0]), (2, [1, 0]))])
async def test_unusable_vectors_are_a_failure(db, body):
    with pytest.raises(ProviderError, match="no usable vectors"):
        await embedder(httpx.Response(200, json=body)).embed(["a", "b"], 2, task_type="t")
    assert await db.fetchval("select status from model_runs") == "failed"


def test_models_match_the_router():
    config = yaml.safe_load((ROOT / "infra/litellm/app/config.yaml").read_text())
    routed = {entry["model_name"]: entry["litellm_params"] for entry in config["model_list"]}
    prices = {entry["model_name"]: entry["model_info"] for entry in config["model_list"]}
    # agent is Hermes's, and claude is paid: only the nightly GPU backlog asks them
    assert not {"agent", "claude"} & MODELS.keys()
    ours = {**MODELS, **EMBEDDING_MODELS, **LocalModel.models, **ClaudeModel.models}
    assert routed.keys() == ours.keys()
    assert all(spec.on_this_pc for spec in EMBEDDING_MODELS.values())
    for name, spec in ours.items():
        assert spec.free == (prices[name]["input_cost_per_token"] == 0
                             and prices[name]["output_cost_per_token"] == 0)
        assert routed[name]["model"].split("/", 1)[1] == spec.model
        assert routed[name]["timeout"] < spec.deadline  # LiteLLM gives up first, and logs it
        assert ("ollama.internal" in routed[name].get("api_base", "")) == spec.on_this_pc
