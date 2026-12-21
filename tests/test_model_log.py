"""Runs of Claude Code, Forge Lite and Grok in model_runs. Calls through LiteLLM: test_llm.py."""
import asyncio
from decimal import Decimal

import pytest

from src import grok_review
from src.db.models import ModelRun
from src.forge_worker import lite
from src.forge_worker.worker import Worker
from src.model_log import log_run, reported_usage
from tests.test_forge_lite import KEY, lite_fakes, part, run_lite  # noqa: F401
from tests.test_forge_worker import (apx, assistant, engine, fakes, git_identity, new_cr,  # noqa: F401
                                     repo, result, settings, wait_for_claude, worker)
from tests.test_grok_review import INIT, RESULT
from tests.test_grok_review import fakes as grok_fakes  # noqa: F401

# As Claude Code 2.1 and Grok Build report it
USAGE = {"total_cost_usd": 0.25, "usage": {"input_tokens": 2, "output_tokens": 70},
         "modelUsage": {"claude-opus-5-5": {"inputTokens": 2, "outputTokens": 70, "costUSD": 0.2,
                                            "cacheReadInputTokens": 9500,
                                            "cacheCreationInputTokens": 700},
                        "claude-haiku-5-5": {"inputTokens": 10, "outputTokens": 5, "costUSD": 0.05}}}
CLAUDE_INIT = {"type": "system", "subtype": "init", "model": "claude-opus-5-5"}


async def logged(db) -> dict:
    (row,) = await db.fetch("select * from model_runs")
    return dict(row)


def test_usage_counts_cached_input_and_every_model():
    assert reported_usage(USAGE) == {"input_tokens": 10_212, "output_tokens": 75,
                                     "cost_usd": Decimal("0.25")}


@pytest.mark.parametrize("report", [
    None, "x", {}, {"modelUsage": [], "total_cost_usd": "1"},
    {"modelUsage": {"m": None, "n": {"inputTokens": -1, "outputTokens": True}}, "total_cost_usd": True},
    {"modelUsage": {"m": {"inputTokens": 2**31 - 1, "cacheReadInputTokens": 5, "outputTokens": 2**31}},
     "total_cost_usd": float("nan")},
    {"total_cost_usd": float("inf")}, {"total_cost_usd": -1}])
def test_usage_that_makes_no_sense_is_unknown(report):
    assert reported_usage(report) == {"input_tokens": None, "output_tokens": None, "cost_usd": None}


# ── The Forge worker ──────────────────────────────────────────────

async def test_a_claude_build_is_logged(client, apx, worker, fakes, db):  # noqa: F811
    fakes.claude(lines=[CLAUDE_INIT, assistant(1), {**result(text="private words"), **USAGE}])
    await new_cr(client)
    await worker.run_once()
    row = await logged(db)
    assert {name: row[name] for name in (
        "task_type", "provider", "model", "routing_class", "input_tokens", "output_tokens",
        "cost_usd", "data_sensitivity", "status", "error")} == {
        "task_type": "forge.build", "provider": "anthropic", "model": "claude-opus-5-5",
        "routing_class": "plan", "input_tokens": 10_212, "output_tokens": 75,
        "cost_usd": Decimal("0.25"), "data_sensitivity": "high", "status": "ok", "error": None}
    assert str(row["project_id"]) == apx["id"] and row["duration_ms"] > 0
    assert "private words" not in str(row)


@pytest.mark.parametrize("plan, error", [
    ({"lines": [result(subtype="error_max_turns", is_error=True)], "exit": 1}, "turn cap"),
    ({"lines": [], "exit": 3}, "exit code 3"),
    ({"lines": [result(is_error=True)]}, "ended with an error")])
async def test_a_failed_build_is_logged_too(client, apx, worker, fakes, db, plan, error):  # noqa: F811
    fakes.claude(**plan)
    await new_cr(client)
    await worker.run_once()
    row = await logged(db)
    assert (row["status"], row["error"], row["model"]) == ("failed", error, "claude")


async def test_a_timed_out_build_is_logged(client, apx, engine, settings, fakes, db):  # noqa: F811
    settings.timeout_minutes = 0.02
    fakes.claude(lines=[CLAUDE_INIT], sleep=60)
    await new_cr(client)
    await Worker(settings, engine).run_once()
    row = await logged(db)
    assert (row["status"], row["error"], row["cost_usd"]) == ("failed", "timed out", None)


async def test_a_build_cut_off_by_a_stopping_worker_is_logged(client, apx, worker, fakes, db):  # noqa: F811
    fakes.claude(lines=[CLAUDE_INIT], sleep=60)
    await new_cr(client)
    job = asyncio.create_task(worker.run_once())
    await wait_for_claude(fakes)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    row = await logged(db)
    assert (row["status"], row["error"]) == ("failed", "cut off")


async def test_a_forge_lite_run_is_logged(client, apx, worker, lite_fakes, settings, db):  # noqa: F811
    # OpenCode counts cached input and reasoning apart from the rest
    tokens = {"total": 165, "input": 100, "output": 20, "reasoning": 5, "cache": {"read": 40, "write": 0}}
    lite_fakes.plan(events=[
        part("step_start"), part("step_finish", reason="tool-calls", tokens=tokens, cost=0),
        part("step_start", "m2"), part("text", "m2", text="Fix a typo"),
        part("step_finish", "m2", reason="stop", tokens=tokens, cost=0)])
    assert (await run_lite(client, worker, db))["status"] == "review"
    row = await logged(db)
    assert {name: row[name] for name in (
        "task_type", "provider", "model", "routing_class", "input_tokens", "output_tokens",
        "cost_usd", "data_sensitivity", "status")} == {
        "task_type": "forge.lite", "provider": "nvidia", "model": settings.lite_model,
        "routing_class": "1.5", "input_tokens": 280, "output_tokens": 50, "cost_usd": Decimal(0),
        "data_sensitivity": "low", "status": "ok"}


async def test_a_forge_lite_problem_is_logged_without_its_text(client, apx, worker, lite_fakes, db):  # noqa: F811
    lite_fakes.plan(events=[{"type": "error", "error": {"data": {"message": f"bad key {KEY}"}}}])
    await run_lite(client, worker, db)
    row = await logged(db)
    assert (row["status"], row["error"]) == ("failed", "ended with an error")


async def test_forge_lite_at_its_turn_cap_is_logged_as_failed(client, apx, worker, lite_fakes,  # noqa: F811
                                                              settings, db):
    settings.max_turns = 2  # what the fake run takes; it ends well, but the worker fails it
    assert (await run_lite(client, worker, db))["status"] == "failed"
    row = await logged(db)
    assert (row["status"], row["error"]) == ("failed", "turn cap")


async def test_a_tool_that_never_started_is_not_logged(client, apx, engine, settings, fakes, db):  # noqa: F811
    settings.claude_bin = str(fakes.bin / "gone")
    await new_cr(client)
    await Worker(settings, engine).run_once()
    assert await db.fetchval("select status from change_requests") == "failed"
    assert await db.fetchval("select count(*) from model_runs") == 0


async def test_forge_lite_is_logged_when_the_cleanup_after_it_fails(client, apx, worker, lite_fakes,  # noqa: F811
                                                                    db, monkeypatch):
    def broken(worktree):
        raise OSError("no")
    monkeypatch.setattr(lite, "remove_nested_git", broken)
    assert (await run_lite(client, worker, db))["status"] == "failed"
    assert (await logged(db))["task_type"] == "forge.lite"


def test_forge_lite_steps_without_tokens_are_unknown():
    run = lite.LiteRun()
    for tokens in (None, "x", {}, {"input": "5", "cache": None}):
        run.count_tokens(tokens)
    assert (run.usage["input_tokens"], run.usage["output_tokens"]) == (None, None)


# ── The Grok review ───────────────────────────────────────────────

async def test_a_grok_review_is_logged(client, apx, grok_fakes, db, capsys):  # noqa: F811
    grok_fakes.grok([{**INIT, "model": "grok-4.7"}, {**RESULT, **USAGE}])
    await grok_review.review(39)
    assert capsys.readouterr().out == ""  # no SQL: what it prints is the comment
    # The review, and the check of its one point, each a row
    rows = {row["task_type"]: dict(row) for row in await db.fetch("select * from model_runs")}
    assert set(rows) == {"grok.review", "grok.review_check"}
    for task_type, row in rows.items():
        assert {name: row[name] for name in (
            "provider", "model", "routing_class", "input_tokens", "output_tokens", "cost_usd",
            "status", "error")} == {
            "provider": "xai", "model": "grok-4.7", "routing_class": "plan", "input_tokens": 10_212,
            "output_tokens": 75, "cost_usd": Decimal("0.25"), "status": "ok", "error": None}
        assert str(row["project_id"]) == apx["id"]


async def test_a_grok_run_without_a_review_is_logged(client, apx, grok_fakes, db):  # noqa: F811
    assert (await client.delete(f"/api/projects/{apx['id']}")).is_success
    grok_fakes.grok([INIT, {**RESULT, "is_error": True}], stderr="words from Grok")
    with pytest.raises(grok_review.ReviewError):
        await grok_review.review(39)
    row = await logged(db)
    assert (row["status"], row["error"], row["project_id"]) == (
        "failed", "Grok stopped without a review.", None)  # project APX is deleted


async def test_grok_that_never_ran_is_not_logged(grok_fakes, db):  # noqa: F811
    (grok_fakes.bin / "grok").unlink()
    with pytest.raises(grok_review.ReviewError, match="not installed"):
        await grok_review.review(39)
    assert await db.fetchval("select count(*) from model_runs") == 0


async def test_a_review_outlives_missing_settings(caplog):
    """As in a worktree, which has no .env. The settings must not end up in the message."""
    from src.config import Settings

    def sessions():
        Settings(database_url="postgresql://me:hunter2@db/x", apex_session_secret="x", jwt_secret_key="")
    await log_run(ModelRun(model="grok"), sessions)
    assert "Failed to log a call to grok (ValidationError)" in caplog.text
    assert "hunter2" not in caplog.text
