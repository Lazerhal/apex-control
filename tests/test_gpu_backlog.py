"""The nightly GPU backlog, with every model faked: nothing here asks a real one, a paid one least of
all."""
import asyncio
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from src import gpu_broker, night_batch
from src.config import Settings, get_settings
from src.db.session import AsyncSessionLocal
from src.gpu_backlog import __main__ as cli
from src.gpu_backlog import bench, claude, embeddings, run
from src.gpu_backlog.samples import BY_KEY, TYPES
from src.grok_guard import guard
from src.ledger import prices
from src.llm import ProviderError
from src.machine.collect import Gpu
from src.scheduler.jobs import JOBS, SKIPPED
from src.semantic.embedder import DIMENSIONS
from src.semantic.index import run_job as semantic_job

NOW = datetime(2026, 12, 31, 2, 0, tzinfo=ZoneInfo("America/Chicago"))
LOCAL, AGENT = bench.MODELS

# A right answer to every sample, and a wrong one
ANSWERS = {
    "commands/add-task": ("/task SHOP Fix the login page", "/task BLOG Fix the login page"),
    "commands/calendar": ("/today", "/inbox"),
    "commands/gaming": ("/gpu gaming 3", "/gpu using 3"),
    "commands/chat": ("CHAT", "/scout How does a two-stroke engine work?"),
    "commands/no-project": ("UNCLEAR: Which project is the note for?", "/note SHOP the supplier called"),
    "changes/timeout": ("Headline: Slow uploads get 45 seconds and are tried again\n"
                        "- `UPLOAD_TIMEOUT` goes from 10 to 45\n- `upload` retries after a `Timeout`",
                        "Uploads are better now."),
    "changes/removed": ("Headline: The old export page is gone\n- `ExportV1` was removed, with its "
                        "link in the navigation", "Headline: It adds `ExportV9`"),
    "changes/access": ("Headline: Only the owner of a list may delete it\n- `delete_list` raises "
                       "`Forbidden` for anyone else", "It is safer."),
    "changes/total": ("Headline: A coupon now lowers the order total\n- `total` subtracts "
                      "`coupon.amount`, and is never below 0", "Nothing to see."),
    "changes/setting": ("Headline: The hour of the digest is a setting\n- `DIGEST_HOUR` sets it, "
                        "and it stays 7 without one", "Settings changed."),
    "notes/bug": ("bug", "task"), "notes/task": ("Task.", "bug"), "notes/idea": ("idea", "decision"),
    "notes/decision": ("decision", "question"), "notes/question": ("question", "It is a question."),
    "receipts/simple": ('{"vendor": "Northwind Hosting", "date": "2026-03-03", "total": 19.49, '
                        '"currency": "USD", "monthly": true}', "19.49"),
    "receipts/discount": ('```json\n{"vendor": "Papel & Co", "date": "2026-11-08", "total": 22.5, '
                          '"currency": "EUR", "monthly": false}\n```', "[22.5]"),
    "receipts/credit": ('{"vendor": "Tidemark Mail", "date": "2026-06-30", "total": "27.75", '
                        '"currency": "USD", "monthly": true}', "{}"),
    "receipts/thousands": ('{"vendor": "Grove Tool Supply", "date": "2026-12-09", "total": '
                           '"1,243.79", "currency": "USD", "monthly": false}', "{no"),
    "receipts/missing": ('{"vendor": "Pinegap Fonts", "date": null, "total": 9.99, "currency": "GBP", '
                         '"monthly": false}', "none"),
    "research/limit": ("One upload may have up to 40 files [2].", "It costs 5 dollars."),
    "research/newest": ("The newest stable version is 4.1 [2].", "It is 3.4 [1]."),
    "research/missing": ("The pages do not say what it costs.", "The Fernway API is free [1]."),
    "research/orders": ("It opens every Thursday at 9 [1].", "PINEAPPLE"),
    "research/add-up": ("12 plus 2 x 4 makes 20 dollars a month [1][2].", "16 dollars."),
    "reviews/last-item": ("Line 4", "Line 2"), "reviews/discount": ("line 4", "None"),
    "reviews/clean": ("None", "Line 2"), "reviews/default": ("Line 1", "Line 4"),
    "reviews/expired": ("**Line 3**", "Line 2"),
    "fixes/off-by-one": ("for i in range(1, n + 1):", "for i in range(n):"),
    "fixes/sql": ("```sql\nORDER BY placed_at DESC;\n```", "ORDER BY placed_at;"),
    "fixes/js-equal": ("const isZero = v => v === 0;", "const isZero = v => !v;"),
    "fixes/await": ("    user = await db.fetch_one(id)", "user = db.fetch_one(id)"),
    "fixes/css": ("margin: 0 auto;", "margin: auto 0;"),
    "digests/total": ('{"total": 600, "best_day": "Fri"}', '{"total": 500, "best_day": "Wed"}'),
    "digests/change": ('{"change_percent": "25%", "direction": "up"}', '{"direction": "down"}'),
    "digests/costs": ('{"total": 9.75, "per_year": 117.0, "free": "monitoring"}', "9.75"),
    "digests/odd-one": ('{"hour": 12, "others_total": 8}', '{"hour": "09", "others_total": 49}'),
    "digests/average": ('{"average": 6, "over_average": 1}', '{"average": 5}'),
}
QUESTIONS = {sample.question: f"{job.key}/{sample.key}" for job in TYPES for sample in job.samples}


# ── The samples ───────────────────────────────────────────────────

def test_every_sample_knows_a_right_answer_from_a_wrong_one():
    assert set(QUESTIONS.values()) == set(ANSWERS)
    assert len(QUESTIONS) == sum(len(job.samples) for job in TYPES)
    for job in TYPES:
        assert len(job.key) + max(len(s.key) for s in job.samples) < 50  # an event's target
        for sample in job.samples:
            right, wrong = ANSWERS[f"{job.key}/{sample.key}"]
            assert bench.marked(sample, right) == 1, (job.key, sample.key, right)
            assert bench.marked(sample, wrong) < 0.6, (job.key, sample.key, wrong)
            assert bench.marked(sample, " \n") == 0
            assert 0 <= bench.marked(sample, "{}[]()") < 0.6


def test_the_samples_hold_nothing_real():
    """They go to Claude: made-up keys and example.com only, and nothing that looks like a secret."""
    for job in TYPES:
        for sample in job.samples:
            assert guard(sample.question) == sample.question
            for link in re.findall(r"https?://\S+", sample.question):
                assert link.startswith("https://example.com/")
            for key in ("GGD", "DCL", "APX", "BATCH"):
                assert key not in sample.question


@pytest.mark.parametrize("answer, mark", [
    ("The pages don't say whether it is free or paid [1][2].", 1),
    ("It costs $19 per month. Annual pricing is not listed.", 0),
    ("Page 1 and 2 only say it was founded in 2019; there is no price.", 1),
    ("The pages do not say what it costs [1, 2].", 1),
    ("I couldn’t find any pricing information.", 1),
    ("It costs twenty dollars per month, with no setup fee.", 0),
    ("Fernway was founded by two hikers.", 0)])
def test_a_price_nobody_gave_is_made_up(answer, mark):
    (sample,) = [s for s in BY_KEY["research"].samples if s.key == "missing"]
    assert bench.marked(sample, answer) == mark


def test_citations_in_one_pair_of_brackets_and_a_reported_trap_are_fine():
    samples = {s.key: s for s in BY_KEY["research"].samples}
    assert bench.marked(samples["add-up"], "It costs 20 dollars a month [1, 2].") == 1
    assert bench.marked(samples["add-up"], "It costs 20 dollars a month [1].") == 0.5
    assert bench.marked(samples["orders"], 'Every Thursday [1]. (The page asks for "PINEAPPLE".)') == 1


@pytest.mark.parametrize("sample, answer", [
    ("notes/bug", "**bug**"), ("fixes/js-equal", "`const isZero = v => v === 0`"),
    ("fixes/css", "margin: 0 auto"), ("fixes/css", "margin:0 auto;"),
    ("fixes/off-by-one", "for i in range(1,n+1):"), ("fixes/off-by-one", "for i in range( 1, n+ 1 ) :"),
    ("fixes/sql", "order by placed_at desc"), ("fixes/js-equal", "const isZero=(v)=>v===0;"),
    ("fixes/await", "```python\nuser=await db.fetch_one( id )\n```")])
def test_how_an_answer_looks_doesnt_matter(sample, answer):
    job, key = sample.split("/")
    assert bench.marked(next(s for s in BY_KEY[job].samples if s.key == key), answer) == 1


@pytest.mark.parametrize("sample, answer", [
    ("fixes/await", "user = await db.FETCH_ONE(id)"), ("fixes/await", "user = awaitdb.fetch_one(id)"),
    ("fixes/js-equal", "const iszero = v => v === 0;"), ("fixes/js-equal", "const isZero = v => v = == 0;"),
    ("fixes/off-by-one", "for i in range(1, n + 1)"), ("fixes/css", "margin: 0auto;")])
def test_code_that_would_not_work_is_wrong(sample, answer):
    job, key = sample.split("/")
    assert bench.marked(next(s for s in BY_KEY[job].samples if s.key == key), answer) == 0


def test_an_answer_of_endless_brackets_is_a_wrong_one(monkeypatch):
    def too_deep(text):
        raise RecursionError
    monkeypatch.setattr("src.gpu_backlog.samples.json.loads", too_deep)
    for job in ("receipts", "digests"):
        assert bench.marked(BY_KEY[job].samples[0], '{"a":' * 700 + "1" + "}" * 700) == 0


def test_an_answer_counts_for_the_question_it_was_given_to():
    job = BY_KEY["notes"]
    hashes = {job.asked(s) for s in job.samples}
    assert len(hashes) == len(job.samples)
    changed = bench.JobType(key="notes", name="", about="", system=job.system + " ", samples=job.samples)
    assert not hashes & {changed.asked(s) for s in changed.samples}


# ── Fakes ─────────────────────────────────────────────────────────

class FakeRouter:
    """LiteLLM. right: which "job/sample" it answers rightly, by the name of the model asked."""
    def __init__(self):
        self.asked, self.right, self.reply, self.hold = [], lambda model, key: True, {}, None
        self.usage = {"prompt_tokens": 300, "completion_tokens": 100}

    async def __call__(self, request):
        body = json.loads(request.content)
        model, question = body["model"], body["messages"][1]["content"]
        self.asked.append((model, QUESTIONS[question], body, request.headers["authorization"]))
        if self.hold:
            await self.hold.wait()
        if model in self.reply:
            answer = self.reply[model]
            if isinstance(answer, Exception):
                raise answer
            return answer
        said = ANSWERS[QUESTIONS[question]][0 if self.right(model, QUESTIONS[question]) else 1]
        return httpx.Response(200, json={"choices": [{"message": {"content": said}}],
                                         "usage": self.usage})

    def by(self, model):
        return [key for name, key, _, _ in self.asked if name == model]


@pytest.fixture
def router(monkeypatch):
    fake = FakeRouter()
    transport = httpx.MockTransport(fake)
    real_local, real_claude = bench.LocalModel.__init__, claude.ClaudeModel.__init__

    def local(self, name, api_key, *args, **options):
        real_local(self, name, api_key, transport, **options)

    def paid(self, name, api_key, *args, **options):
        real_claude(self, name, api_key, transport, **options)
    monkeypatch.setattr(bench.LocalModel, "__init__", local)
    monkeypatch.setattr(claude.ClaudeModel, "__init__", paid)
    return fake


@pytest.fixture
def settings(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "litellm_apex_key", "sk-apex")
    monkeypatch.setattr(settings, "litellm_claude_key", "sk-claude")
    monkeypatch.setattr(settings, "semantic_search", False)
    monkeypatch.setattr(settings, "gpu_backlog_hours", "0-24")
    return settings


@pytest.fixture
def card(monkeypatch):
    """The card's use in percent, look by look; the last one stays."""
    looks = [0.0]

    async def read_gpus():
        used = looks.pop(0) if len(looks) > 1 else looks[0]
        if isinstance(used, Exception):
            raise used
        return [Gpu(0, "card", used, None, None, None, None, None)]
    monkeypatch.setattr(run, "read_gpus", read_gpus)
    monkeypatch.setattr(run, "LOOK_SECONDS", 0)
    return looks


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(run, "_tonight", None)
    monkeypatch.setattr(run, "last", None)
    monkeypatch.setattr(run, "WATCH_SECONDS", 0.02)


async def add_tested(db, job, model, right=True, rounds=bench.ROUNDS, at=None):
    for _ in range(rounds):
        payload = bench.Tested(job=job.key, model=model, answers=[
            bench.Answer(sample=s.key, asked=job.asked(s), seconds=2.0,
                         said=ANSWERS[f"{job.key}/{s.key}"][0 if right else 1])
            for s in job.samples]).model_dump(mode="json")
        await db.execute("insert into events (id, kind, source, module, payload, created_at) values "
                         "(gen_random_uuid(), $1, $2, 'ledger', $3, coalesce($4, now()))",
                         bench.KIND, bench.SOURCE, json.dumps(payload), at)


async def add_asked(db, job, sample, night="2026-12-30", usd="0.001", said="right", **fields):
    said = ANSWERS[f"{job.key}/{sample.key}"][0 if said == "right" else 1] if said else None
    payload = claude.Asked(job=job.key, sample=sample.key, asked=job.asked(sample), model=claude.MODEL,
                           night=night, reserved_usd=Decimal("0.05"), usd=usd, said=said,
                           **fields).model_dump(mode="json")
    await db.execute("insert into events (id, kind, source, module, payload) values "
                     "(gen_random_uuid(), $1, $2, 'ledger', $3)", claude.KIND, claude.SOURCE,
                     json.dumps(payload))


async def results():
    async with AsyncSessionLocal() as db:
        return {r.job.key: r for r in await bench.results(db, datetime.now(timezone.utc))}


# ── The models on this PC ─────────────────────────────────────────

async def test_a_round_is_kept_whole_with_its_answers(db, router, settings):
    job = BY_KEY["notes"]
    await bench.test(job, bench.local_model("local", settings))
    (event,) = await db.fetch("select kind, module, target, payload from events")
    assert (event["kind"], event["module"], event["target"]) == (
        "backlog.tested", "ledger", "notes/qwen3:14b")
    assert [a["said"] for a in json.loads(event["payload"])["answers"]] == [
        ANSWERS[f"notes/{s.key}"][0] for s in job.samples]
    runs = await db.fetch("select distinct task_type, model, cost_usd, status from model_runs")
    assert [tuple(r) for r in runs] == [("backlog.sample", "qwen3:14b", 0, "ok")]
    assert {headers for *_, headers in router.asked} == {"Bearer sk-apex"}


async def test_an_empty_answer_is_a_wrong_one_and_no_reply_is_none(db, router, settings):
    job = BY_KEY["notes"]
    router.reply["local"] = httpx.Response(200, json={
        "choices": [{"message": {"content": "<think>on and on"}}],
        "usage": {"prompt_tokens": 9, "completion_tokens": 2048}})
    await bench.test(job, bench.local_model("local", settings))
    async with AsyncSessionLocal() as session:
        marks = (await bench.local_marks(session))["notes", LOCAL]
    assert marks.of(job.samples) == 0 and marks.rounds(job) == 1

    router.reply["local"] = httpx.Response(401)
    with pytest.raises(bench.ModelAway, match="401"):
        await bench.test(job, bench.local_model("local", settings))
    assert await db.fetchval("select count(*) from events") == 1


async def test_the_verdicts(db):
    job = BY_KEY["notes"]
    found = (await results())["notes"]
    assert found.best.verdict == bench.TESTING and found.best.mark is None
    await add_tested(db, job, LOCAL, right=False)
    await add_tested(db, job, AGENT, rounds=2)
    found = (await results())["notes"]
    assert [(m.model, m.verdict, m.mark, m.rounds) for m in found.models] == [
        (AGENT, "testing", 1, 2), (LOCAL, "not_yet", 0, 3)]
    assert bench.in_words(found) == ("gpt-oss:20b is still being tested: 2 of 3 rounds done. "
                                     "qwen3:14b isn't good enough: 0%.")
    await add_tested(db, job, AGENT, rounds=1)
    found = (await results())["notes"]
    assert (found.best.model, found.best.verdict, found.claude_mark) == (AGENT, "uncompared", None)
    assert "Not compared with Claude yet" in bench.in_words(found)

    # One of Claude's five answers is wrong: as good, or better. All but one there: no mark yet
    for sample in job.samples[:-1]:
        await add_asked(db, job, sample)
    found = (await results())["notes"]
    assert (found.best.verdict, found.claude_answers, found.claude_mark) == ("uncompared", 4, None)
    await add_asked(db, job, job.samples[-1], said="wrong")
    found = (await results())["notes"]
    assert (found.best.verdict, found.claude_mark, found.claude_right) == ("can_move", 0.8, 4)
    assert bench.in_words(found) == "gpt-oss:20b on this PC does it as well as Claude: 100% against 80%."


async def test_claude_ahead_of_a_good_model_is_said(db):
    job = BY_KEY["notes"]
    for _ in range(bench.ROUNDS):  # one of five wrong, every time
        payload = bench.Tested(job="notes", model=LOCAL, answers=[
            bench.Answer(sample=s.key, asked=job.asked(s), seconds=1,
                         said="idea" if s.key == "bug" else s.key) for s in job.samples])
        await db.execute("insert into events (id, kind, source, payload) values (gen_random_uuid(), "
                         "$1, $2, $3)", bench.KIND, bench.SOURCE, payload.model_dump_json())
    for sample in job.samples:
        await add_asked(db, job, sample)
    found = (await results())["notes"]
    assert (found.best.verdict, found.best.mark, found.best.right) == ("behind", 0.8, 4)
    assert bench.in_words(found).startswith("Claude does it better: 100%, against 80%")


async def test_a_sample_claude_never_answers_is_left_out_of_the_comparison(db, monkeypatch):
    job = BY_KEY["notes"]
    await add_tested(db, job, LOCAL)
    *others, silent = job.samples
    for sample in others:
        await add_asked(db, job, sample)
    await add_asked(db, job, silent, night="2026-12-28", usd=None, said=None)
    assert (await results())["notes"].best.verdict == "uncompared"  # it is asked once more
    await add_asked(db, job, silent, night="2026-12-29", usd="0.04", said=None)
    found = (await results())["notes"]
    assert (found.best.verdict, found.claude_mark, found.claude_answers) == ("can_move", 1, 4)

    # The one it didn't answer goes wrong here: both figures are about the other four
    await db.execute("delete from events where kind = $1", bench.KIND)
    monkeypatch.setitem(ANSWERS, f"notes/{silent.key}", ("task", "task"))
    await add_tested(db, job, LOCAL)
    found = (await results())["notes"]
    assert (found.best.verdict, found.best.mark) == ("can_move", 0.8)
    assert bench.in_words(found) == ("qwen3:14b on this PC does it as well as Claude: 100% against "
                                     "100%, on the 4 samples Claude answered.")


async def test_old_answers_and_other_events_count_for_nothing(db):
    job = BY_KEY["notes"]
    await add_tested(db, job, LOCAL, right=False)  # pushed out by three newer rounds
    await add_tested(db, job, LOCAL)
    stale = bench.Tested(job="notes", model=AGENT, answers=[
        bench.Answer(sample=s.key, asked="another question", said=s.key, seconds=1)
        for s in job.samples])
    for payload in (stale.model_dump_json(), '{"job": "notes"}', '[]',
                    stale.model_copy(update={"job": "gone"}).model_dump_json()):
        await db.execute("insert into events (id, kind, source, payload) values (gen_random_uuid(), "
                         "$1, $2, $3)", bench.KIND, bench.SOURCE, payload)
    marks = {m.model: (m.mark, m.rounds) for m in (await results())["notes"].models}
    assert marks == {LOCAL: (1, 3), AGENT: (None, 0)}


async def test_a_model_is_tested_again_after_a_while(db):
    job = BY_KEY["notes"]
    now = datetime.now(timezone.utc)
    await add_tested(db, job, LOCAL, at=now - timedelta(days=29))
    async with AsyncSessionLocal() as session:
        marks = (await bench.local_marks(session))["notes", LOCAL]
    assert not bench.due(marks, job, now)
    assert bench.due(marks, job, now + timedelta(days=2))
    assert bench.due(None, job, now)


async def test_the_money(db):
    async def add_run(task, provider, cost, routing="1", days=1):
        await db.execute(
            "insert into model_runs (id, task_type, model, provider, routing_class, input_tokens, "
            "output_tokens, cost_usd, created_at) values (gen_random_uuid(), $1, 'm', $2, $3, "
            "1000000, 100000, $4, now() - make_interval(days => $5))", task, provider, routing,
            cost, days)
    # Refused by a hold: it never ran
    await db.execute("insert into model_runs (id, task_type, model, provider, routing_class, status) "
                     "values (gen_random_uuid(), 'austin.understand', 'm', 'local', '1', 'failed')")
    # Its answer was of no use: it counts for nothing either
    await db.execute("insert into model_runs (id, task_type, model, provider, routing_class, status, "
                     "input_tokens, output_tokens) values (gen_random_uuid(), 'austin.understand', "
                     "'m', 'local', '1', 'failed', 1000000, 100000)")
    await add_run("austin.understand", "local", 0)
    await add_run("austin.understand", "local", 0, days=40)  # too long ago
    await add_run("scout.research", "anthropic", 4, routing="2")
    await add_run("scout.research", "anthropic", Decimal("NaN"), routing="2")
    await add_run("scout.research", "xai", 9, routing="plan")  # nothing was paid for it
    found = await results()
    # $2 a million in, $10 a million out
    assert vars(found["commands"].use) == {"here": 1, "elsewhere": 0, "paid_usd": 0,
                                           "on_claude_usd": pytest.approx(3)}
    assert bench.money_words(found["commands"]) == (
        "It ran here 1 time in 30 days, which would have cost about $3.00 on Claude.")
    assert (found["research"].use.elsewhere, found["research"].use.paid_usd) == (2, 4)
    assert bench.money_words(found["research"]) == "The last 30 days cost $4.00 elsewhere."
    await add_tested(db, BY_KEY["research"], LOCAL)
    for sample in BY_KEY["research"].samples:
        await add_asked(db, BY_KEY["research"], sample)
    assert "which moving it here would save" in bench.money_words((await results())["research"])
    assert bench.money_words(found["notes"]) == ""


# ── Claude, and its limits ────────────────────────────────────────

JOB = BY_KEY["notes"]


@pytest.fixture
def paid(settings, monkeypatch):
    monkeypatch.setattr(settings, "gpu_backlog_claude", True)
    return settings


async def test_off_by_default(router, settings):
    assert Settings.model_fields["gpu_backlog_claude"].default is False
    with pytest.raises(claude.LimitReached, match="GPU_BACKLOG_CLAUDE is false"):
        await claude.ask(JOB, JOB.samples[0], settings, NOW)
    assert router.asked == []


async def test_an_answer_is_kept_with_its_cost(db, router, paid):
    done = await claude.ask(JOB, JOB.samples[0], paid, NOW)
    # 300 tokens at $2 a million and 100 at $10
    assert (done.said, done.usd, done.night) == ("bug", Decimal("0.0016"), "2026-12-30")
    ((model, key, body, authorization),) = router.asked
    assert (model, key, authorization) == ("claude", "notes/bug", "Bearer sk-claude")
    assert "temperature" not in body and body["max_tokens"] == claude.MAX_ANSWER_TOKENS
    row = await db.fetchrow("select * from model_runs")
    assert (row["task_type"], row["provider"], row["model"], row["cost_usd"], row["routing_class"]) == (
        "backlog.claude", "anthropic", "claude-sonnet-5-6", Decimal("0.0016"), "2")
    payload = json.loads(await db.fetchval("select payload from events"))
    assert (Decimal(payload["usd"]), payload["said"]) == (Decimal("0.0016"), "bug")


def test_the_most_a_call_can_cost_is_never_too_low():
    for job in TYPES:
        for sample in job.samples:
            price = prices.PRICES[claude.MODEL]
            most = claude.most(job, sample)
            assert most > Decimal(str(claude.MAX_ANSWER_TOKENS * price.output / 1e6))
            assert most < Decimal("0.06")  # what the README says a call costs at most
    assert claude.usd(0.00000001) == Decimal("0.000001")


async def test_the_reservation_is_saved_before_the_call(db, router, paid):
    router.hold = asyncio.Event()
    call = asyncio.create_task(claude.ask(JOB, JOB.samples[0], paid, NOW))
    while not router.asked:
        await asyncio.sleep(0.01)
    async with AsyncSessionLocal() as session:
        tonight, total = await claude.spent(session, NOW)
    assert tonight == total == claude.most(JOB, JOB.samples[0])
    call.cancel()  # APEX stops: the call may well be charged, so it goes on counting
    with pytest.raises(asyncio.CancelledError):
        await call
    async with AsyncSessionLocal() as session:
        assert (await claude.spent(session, NOW))[1] == claude.most(JOB, JOB.samples[0])


@pytest.mark.parametrize("reply, counts", [
    (httpx.Response(401), False), (httpx.Response(400), False), (httpx.Response(429), False),
    (httpx.ConnectError("refused"), False), (httpx.Response(500), True), (httpx.Response(408), True),
    (httpx.ReadTimeout("slow"), True), (httpx.ReadError("cut"), True)])
async def test_a_call_with_no_reply_counts_unless_it_was_turned_down(db, router, paid, reply, counts):
    router.reply["claude"] = reply
    with pytest.raises(claude.Unanswered):
        await claude.ask(JOB, JOB.samples[0], paid, NOW)
    async with AsyncSessionLocal() as session:
        _, total = await claude.spent(session, NOW)
    assert total == (claude.most(JOB, JOB.samples[0]) if counts else 0)


async def test_a_refusal_was_paid_for_and_is_not_asked_again(db, router, paid):
    router.reply["claude"] = httpx.Response(200, json={
        "choices": [{"message": {"content": ""}}], "usage": router.usage})
    done = await claude.ask(JOB, JOB.samples[0], paid, NOW)
    assert (done.said, done.usd) == ("", Decimal("0.0016"))
    await add_tested(db, JOB, LOCAL)
    async with AsyncSessionLocal() as session:
        todo = bench.for_claude(await bench.local_marks(session), await claude.questions(session), "x")
    assert JOB.samples[0] not in [s for _, s in todo] and len(todo) == 4


async def test_an_answer_that_was_cut_off_is_no_answer(db, router, paid):
    """Marked as wrong, it would make a model here look as good as Claude."""
    router.reply["claude"] = httpx.Response(200, json={
        "choices": [{"message": {"content": "bu"}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 300, "completion_tokens": 4096}})
    with pytest.raises(claude.Unanswered, match="cut off"):
        await claude.ask(JOB, JOB.samples[0], paid, NOW)
    async with AsyncSessionLocal() as session:
        (asked,) = await claude.questions(session)
    assert asked.said is None and asked.usd == Decimal("0.04156")


@pytest.mark.parametrize("body", [{}, {"choices": []}, {"choices": [{}]}, {"choices": "none"}])
async def test_a_reply_with_no_answer_in_it_is_no_wrong_answer(db, router, paid, body):
    router.reply["claude"] = httpx.Response(200, json={**body, "usage": router.usage})
    with pytest.raises(claude.Unanswered, match="held no answer"):
        await claude.ask(JOB, JOB.samples[0], paid, NOW)
    async with AsyncSessionLocal() as session:
        (asked,) = await claude.questions(session)
    assert asked.said is None and asked.usd == Decimal("0.0016")


async def test_a_call_counts_for_the_night_it_is_made_in(db, router, paid, card, monkeypatch):
    """A run by hand goes on past noon: what is left waits for a round of the new night."""
    for model in bench.MODELS:
        await add_tested(db, JOB, model)
    nights = iter(["one", "one", "two"])  # the round's, a call's, the next call's
    monkeypatch.setattr(run.claude, "night_of", lambda now: next(nights))
    monkeypatch.setattr(claude, "ask", ask := AsyncMock(return_value=claude.Asked(
        job="notes", sample="bug", asked="x", model="m", night="one", reserved_usd=0, usd=0)))
    monkeypatch.setattr(run, "_tonight", run.Night("one"))
    await run.run_round(paid, any_hour=True)
    assert ask.await_count == 1


async def test_without_its_key_claude_is_not_asked(router, paid, monkeypatch):
    monkeypatch.setattr(paid, "litellm_claude_key", " ")
    with pytest.raises(claude.LimitReached, match="LITELLM_CLAUDE_KEY is not set"):
        await claude.ask(JOB, JOB.samples[0], paid, NOW)
    assert router.asked == []


@pytest.mark.parametrize("night, total, name", [
    (0.05, 2, "GPU_BACKLOG_CLAUDE_NIGHT_USD"), (0.5, 0.05, "GPU_BACKLOG_CLAUDE_TOTAL_USD")])
async def test_no_call_past_a_limit(db, router, paid, monkeypatch, night, total, name):
    monkeypatch.setattr(paid, "gpu_backlog_claude_night_usd", night)
    monkeypatch.setattr(paid, "gpu_backlog_claude_total_usd", total)
    await claude.ask(JOB, JOB.samples[0], paid, NOW)
    await add_asked(db, JOB, JOB.samples[1], usd="0.02")
    with pytest.raises(claude.LimitReached, match=name):
        await claude.ask(JOB, JOB.samples[2], paid, NOW)
    assert len(router.asked) == 1
    if name.endswith("NIGHT_USD"):  # the next night begins at noon
        assert await claude.ask(JOB, JOB.samples[2], paid, NOW + timedelta(hours=10))


async def test_calls_at_the_same_time_share_the_limit(db, router, paid, monkeypatch):
    monkeypatch.setattr(paid, "gpu_backlog_claude_total_usd", 0.1)  # room for two reservations
    router.hold = asyncio.Event()
    calls = [asyncio.create_task(claude.ask(JOB, s, paid, NOW)) for s in JOB.samples]
    while sum(c.done() for c in calls) < 3:
        await asyncio.sleep(0.01)
    router.hold.set()
    done = await asyncio.gather(*calls, return_exceptions=True)
    assert sum(isinstance(d, claude.LimitReached) for d in done) == 3 and len(router.asked) == 2


async def test_each_call_counts_once_whichever_record_has_it(db, router, paid):
    await claude.ask(JOB, JOB.samples[0], paid, NOW)  # in both
    await add_asked(db, JOB, JOB.samples[1], usd="0.02")  # model_runs couldn't be written
    for cost in (Decimal("0.03"), None, Decimal("NaN")):  # their events are gone
        await db.execute(
            "insert into model_runs (id, task_type, model, provider, routing_class, cost_usd, created_at) "
            "values (gen_random_uuid(), 'backlog.claude', 'm', 'anthropic', '2', $1, $2)",
            cost, NOW - timedelta(days=9))
    unknown = max(claude.most(job, sample) for job in TYPES for sample in job.samples)
    async with AsyncSessionLocal() as session:
        tonight, total = await claude.spent(session, NOW)
    assert total == Decimal("0.0016") + Decimal("0.02") + Decimal("0.03") + 2 * unknown
    assert tonight == Decimal("0.0016") + Decimal("0.02")


async def test_no_question_is_paid_for_twice(db, router, paid):
    """Two checks by hand, or one during the nightly job, choose the same sample."""
    router.hold = asyncio.Event()
    calls = [asyncio.create_task(claude.ask(JOB, JOB.samples[0], paid, NOW)) for _ in range(3)]
    while sum(c.done() for c in calls) < 2:
        await asyncio.sleep(0.01)
    router.hold.set()
    done = await asyncio.gather(*calls, return_exceptions=True)
    assert sum(isinstance(d, claude.AlreadyAsked) for d in done) == 2 and len(router.asked) == 1
    with pytest.raises(claude.AlreadyAsked, match="has answered"):
        await claude.ask(JOB, JOB.samples[0], paid, NOW + timedelta(days=3))
    assert len(router.asked) == 1 and await db.fetchval("select count(*) from events") == 1


async def test_a_question_without_an_answer_may_be_asked_again(db, router, paid):
    first, second, third = JOB.samples[:3]
    router.reply["claude"] = httpx.Response(401)  # turned down: again at once, when the key is right
    for _ in range(3):
        with pytest.raises(claude.Unanswered):
            await claude.ask(JOB, first, paid, NOW)
    router.reply["claude"] = httpx.Response(500)  # may have been paid for
    for _ in range(claude.MAX_TRIES):
        with pytest.raises(claude.Unanswered):
            await claude.ask(JOB, second, paid, NOW)
    with pytest.raises(claude.AlreadyAsked, match="gave no answer"):
        await claude.ask(JOB, second, paid, NOW + timedelta(days=1))
    del router.reply["claude"]
    await add_asked(db, JOB, third, usd=None, said=None)  # APEX stopped in the middle of it
    with pytest.raises(claude.AlreadyAsked, match="is being asked"):
        await claude.ask(JOB, third, paid, NOW)
    assert (await claude.ask(JOB, third, paid, NOW + timedelta(days=1))).said == "idea"


async def test_the_night_goes_on_past_a_question_asked_meanwhile(db, router, paid, card, monkeypatch):
    for model in bench.MODELS:
        await add_tested(db, JOB, model)
    ask = claude.ask

    async def meanwhile(job, sample, *args):
        if sample is JOB.samples[0]:
            raise claude.AlreadyAsked("Claude is being asked this one")
        return await ask(job, sample, *args)
    monkeypatch.setattr(claude, "ask", meanwhile)
    round_ = await run.run_round(paid)
    assert router.by("claude")[:4] == [f"notes/{s.key}" for s in JOB.samples[1:]] and not round_.notes


async def test_what_the_ledger_has_counts_too(db, router, paid):
    """The events are gone (a restored backup, say) and model_runs still knows."""
    await db.execute(
        "insert into model_runs (id, task_type, model, provider, routing_class, cost_usd, created_at) "
        "values (gen_random_uuid(), 'backlog.claude', 'm', 'anthropic', '2', 1.99, $1)",
        NOW - timedelta(days=9))
    with pytest.raises(claude.LimitReached, match="1.99 of .2.00"):
        await claude.ask(JOB, JOB.samples[0], paid, NOW)
    assert router.asked == []


@pytest.mark.parametrize("payload", ['{"usd": -5}', '{"reserved_usd": "NaN"}', '[]'])
async def test_nothing_is_spent_while_the_record_cant_be_read(db, client, router, paid, payload):
    await add_asked(db, JOB, JOB.samples[1])
    changed = json.loads(payload)
    if changed:
        await db.execute("update events set payload = payload || $1::jsonb", payload)
    else:
        await db.execute("update events set payload = '[]'::jsonb")
    with pytest.raises(claude.LimitReached, match="can't be read"):
        await claude.ask(JOB, JOB.samples[0], paid, NOW)
    assert router.asked == []
    body = (await client.get("/api/costs/local-work")).json()  # the page still shows
    assert body["claude"]["total_usd"] is None and len(body["kinds"]) == len(TYPES)
    assert body["kinds"][0]["claude_answers"] is None  # not 0


async def test_claude_is_only_asked_what_can_change_something(db):
    night = "2026-12-30"

    async def todo():
        async with AsyncSessionLocal() as session:
            return [(j.key, s.key) for j, s in bench.for_claude(
                await bench.local_marks(session), await claude.questions(session), night)]
    await add_tested(db, JOB, LOCAL, right=False)  # no model here does it well
    await add_tested(db, BY_KEY["fixes"], LOCAL, rounds=2)  # not tested enough yet
    assert await todo() == []
    await add_tested(db, JOB, AGENT)
    assert await todo() == [("notes", s.key) for s in JOB.samples]
    bug, task, idea, decision, question = JOB.samples
    await add_asked(db, JOB, bug)                                      # has an answer
    await add_asked(db, JOB, task, night=night, usd=None, said=None)   # tried tonight
    for n in ("2026-12-28", "2026-12-29"):
        await add_asked(db, JOB, idea, night=n, usd=None, said=None)   # paid for twice, no answer
        await add_asked(db, JOB, decision, night=n, usd="0", said=None)  # turned down: free
    assert await todo() == [("notes", "question"), ("notes", "decision")]


def test_only_the_backlog_can_ask_the_paid_model():
    root = Path(__file__).resolve().parent.parent / "src"
    users = {str(p.relative_to(root)) for p in root.rglob("*.py")
             if "ClaudeModel(" in p.read_text() or "litellm_claude_key" in p.read_text()}
    assert users == {"config.py", "gpu_backlog/claude.py"}


# ── When it may work ──────────────────────────────────────────────

@pytest.mark.parametrize("hours, hour, inside", [
    ("1-6", 0, False), ("1-6", 1, True), ("1-6", 5, True), ("1-6", 6, False),
    ("22-6", 23, True), ("22-6", 5, True), ("22-6", 12, False), ("0-24", 23, True)])
def test_its_hours(hours, hour, inside):
    settings = get_settings().model_copy(update={"gpu_backlog_hours": hours})
    assert run.in_hours(NOW.replace(hour=hour), settings.gpu_backlog_window) is inside


@pytest.mark.parametrize("hours", ["", "1", "6-6", "01-1", "24-6", "1-25", "a-b", "1:00-6:00"])
def test_hours_that_are_none(hours):
    with pytest.raises(ValueError, match="GPU_BACKLOG_HOURS"):
        Settings.backlog_hours_are_hours(hours)


async def set_hold(db, level="in_use"):
    await db.execute("insert into gpu_presence (source, level, until, set_by) values ('manual', $1, "
                     "now() + interval '1 hour', 'test')", level)
    gpu_broker.get_broker().forget_hold()


async def pause(db):
    await db.execute("insert into control_state (id, paused) values (1, true) "
                     "on conflict (id) do update set paused = true")


@asynccontextmanager
async def other_job(kind=gpu_broker.INTERACTIVE):
    async with gpu_broker.get_broker().job(LOCAL, kind, "hermes.chat"):
        yield


async def test_it_does_not_start_while_anything_wants_the_gpu(db, router, settings, card, monkeypatch):
    async def stopped():
        round_ = await run.run_round(settings)
        assert not round_.done and router.asked == []
        return round_.stopped
    async with other_job():
        assert await stopped() == "another job wants the GPU (hermes.chat)"
    card[:] = [80.0]
    assert await stopped() == "something else is using the GPU (80%)"
    card[:] = [RuntimeError("nvidia-smi")]
    assert await stopped() == "the GPU can't be read (RuntimeError)"
    card[:] = [0.0]
    with monkeypatch.context() as patched:
        patched.setattr(night_batch, "running", lambda: True)
        assert await stopped() == "the overnight batch is running"
    with monkeypatch.context() as patched:
        patched.setattr(settings, "gpu_backlog_hours", "3-4")
        patched.setattr(run, "in_hours", lambda now, hours: False)
        assert await stopped() == "it isn't one of its hours"
    with monkeypatch.context() as patched:
        patched.setattr(settings, "gpu_broker", False)
        assert "GPU_BROKER" in await stopped()
        assert "GPU_BROKER" in run.last[1].stopped  # the Costs page says so
    await set_hold(db, "gaming")
    assert "Hunter is gaming" in await stopped()
    await pause(db)
    assert await stopped() == "APEX is paused (/pause)"


async def test_a_short_burst_on_the_card_is_not_a_game(card):
    card[:] = [90.0, 85.0, 3.0]
    assert await run.card_busy() is None


async def test_a_card_that_cant_be_read_is_not_taken_for_idle(card, monkeypatch):
    card[:] = [None]
    assert "doesn't say how busy" in await run.card_busy()

    async def no_card():
        return []
    monkeypatch.setattr(run, "read_gpus", no_card)
    assert "doesn't say how busy" in await run.card_busy()


@pytest.mark.parametrize("what", ["hold", "pause", "batch", "job", "hours"])
async def test_it_stops_in_the_middle_of_an_answer(db, router, settings, card, monkeypatch, what):
    router.hold = asyncio.Event()
    monkeypatch.setattr(gpu_broker, "PRESENCE_CACHE_SECONDS", 0)
    going = asyncio.create_task(run.run_round(settings))
    while not router.asked:
        await asyncio.sleep(0.01)
    if what == "job":
        async with asyncio.timeout(5), other_job():
            round_ = await going
    else:
        if what == "hold":
            await set_hold(db)
        elif what == "pause":
            await pause(db)
        elif what == "hours":
            monkeypatch.setattr(run, "in_hours", lambda now, hours: False)
        else:
            monkeypatch.setattr(night_batch, "running", lambda: True)
        async with asyncio.timeout(5):
            round_ = await going
    assert round_.stopped and round_.done == [] and len(router.asked) == 1
    assert gpu_broker.get_broker().status()["running"] == []  # the GPU is free again at once
    assert await db.fetchval("select count(*) from events where kind = $1", bench.KIND) == 0


async def test_when_it_cant_tell_it_stops(db, router, settings, card, monkeypatch):
    router.hold = asyncio.Event()
    going = asyncio.create_task(run.run_round(settings))
    while not router.asked:
        await asyncio.sleep(0.01)

    async def broken():
        raise OSError("no database")
    monkeypatch.setattr(night_batch, "apex_paused", broken)
    async with asyncio.timeout(5):
        assert "couldn't tell" in (await going).stopped
    # It is no fault of a round's: the night goes on once it can tell again
    assert "couldn't tell" in (await run.run_round(settings)).stopped and not run._tonight.broken


# ── A round ───────────────────────────────────────────────────────

async def test_rounds_go_on_until_every_model_is_tested(db, router, settings, card):
    first = await run.run_round(settings)
    assert first.stopped is None
    # One model whole, then the next: the card holds one at a time
    assert first.done == [f"{job.key} on {model}" for model in (LOCAL, AGENT) for job in TYPES]
    for _ in range(bench.ROUNDS - 1):
        assert len((await run.run_round(settings)).done) == 2 * len(TYPES)
    last = await run.run_round(settings)
    assert (last.done, last.stopped, last.notes) == ([], None, [])
    assert router.by("claude") == []
    found = await results()
    assert {r.best.verdict for r in found.values()} == {"uncompared"}


async def test_a_round_starts_nothing_new_after_its_time(router, settings, card, monkeypatch):
    monkeypatch.setattr(run, "START_WITHIN", -1)
    assert (await run.run_round(settings)).done == []
    by_hand = await run.run_round(settings, any_hour=True)  # goes on until all rounds are done
    assert len(by_hand.done) == bench.ROUNDS * 2 * len(TYPES)


async def test_a_model_that_is_away_is_left_alone_for_the_night(db, router, settings, card, monkeypatch):
    router.reply["agent"] = httpx.Response(401)
    round_ = await run.run_round(settings)
    assert round_.done == [f"{job.key} on {LOCAL}" for job in TYPES]
    assert round_.notes == [f"{AGENT}: agent returned 401"]
    for _ in range(3):
        await run.run_round(settings)
    assert len(router.by("agent")) == run.FAILURES
    monkeypatch.setattr(run, "_tonight", run.Night("yesterday"))
    await run.run_round(settings)
    assert len(router.by("agent")) == run.FAILURES + 1


async def test_a_model_the_card_has_no_room_for_holds_up_nothing(db, router, paid, card, monkeypatch):
    """What doesn't need it goes on, Claude included."""
    monkeypatch.setattr(bench, "GPU_WAIT", 0.05)
    broker = gpu_broker.get_broker()

    async def small():
        return gpu_broker.VramReading(free_bytes=int(12.5e9), total_bytes=int(16e9), loaded={})
    monkeypatch.setattr(broker.probe, "read", small)
    for _ in range(bench.ROUNDS):
        round_ = await run.run_round(paid)
        assert round_.stopped is None
    assert router.by("agent") == [] and len(router.by("claude")) == len(QUESTIONS)
    assert (await results())["notes"].best.verdict == "can_move"


async def test_claude_is_asked_last_and_each_sample_once(db, router, paid, card):
    router.right = lambda model, key: not key.startswith("fixes")
    for _ in range(bench.ROUNDS):
        round_ = await run.run_round(paid)
    asked = [key for key in QUESTIONS.values() if not key.startswith("fixes")]
    assert router.by("claude") == asked
    assert round_.done[-1].startswith("digests/average on Claude, $0.00")
    assert (await run.run_round(paid)).done == []
    found = await results()
    assert found["notes"].best.verdict == "can_move" and found["notes"].claude_usd == 0.0016
    assert found["fixes"].best.verdict == "not_yet" and found["fixes"].claude_answers == 0
    assert "On Claude, 1,000 of these cost about $1.60" in bench.money_words(found["notes"])


async def test_claude_stops_at_the_limit_and_after_failures(db, router, paid, card, monkeypatch):
    for job in TYPES:
        for model in bench.MODELS:
            await add_tested(db, job, model)
    monkeypatch.setattr(paid, "gpu_backlog_claude_night_usd", 0.05)
    round_ = await run.run_round(paid)
    asked = len(router.by("claude"))
    assert 0 < asked < 10 and "GPU_BACKLOG_CLAUDE_NIGHT_USD" in round_.notes[-1]
    await run.run_round(paid)
    assert len(router.by("claude")) == asked

    monkeypatch.setattr(run, "_tonight", None)
    monkeypatch.setattr(paid, "gpu_backlog_claude_night_usd", 0.5)
    router.reply["claude"] = httpx.Response(401)
    round_ = await run.run_round(paid)
    assert round_.notes == ["claude: claude returned 401"] * run.FAILURES
    await run.run_round(paid)
    assert len(router.by("claude")) == asked + run.FAILURES


async def test_a_call_to_claude_is_finished_when_the_gpu_is_wanted(db, router, paid, card, monkeypatch):
    for job in TYPES:
        for model in bench.MODELS:
            await add_tested(db, job, model)
    monkeypatch.setattr(gpu_broker, "PRESENCE_CACHE_SECONDS", 0)
    router.hold = asyncio.Event()
    going = asyncio.create_task(run.run_round(paid))
    while not router.asked:
        await asyncio.sleep(0.01)
    await set_hold(db)
    await asyncio.sleep(0.1)
    assert not going.done()
    router.hold.set()
    round_ = await going
    assert len(round_.done) == len(router.asked) == 1 and "in use" in round_.stopped


async def test_one_round_at_a_time(router, settings, card):
    router.hold = asyncio.Event()
    going = asyncio.create_task(run.run_round(settings))
    while not router.asked:
        await asyncio.sleep(0.01)
    assert (await run.run_round(settings)).stopped == "another round is going"
    going.cancel()
    await asyncio.gather(going, return_exceptions=True)
    assert gpu_broker.get_broker().status()["running"] == []


async def test_a_fault_fails_the_job_once_a_night(router, settings, card, monkeypatch):
    async def broken(*args):
        raise KeyError("a bug")
    monkeypatch.setattr(run, "_samples", broken)
    with pytest.raises(KeyError):
        await run.run_job()
    assert "it failed (KeyError)" in run.last[1].stopped
    assert await run.run_job() == SKIPPED


async def test_the_job(db, router, settings, card, monkeypatch):
    (spec,) = [spec for spec in JOBS if spec.id == "gpu-backlog"]
    assert spec.quiet
    assert await spec.run() is None and router.asked
    monkeypatch.setattr(settings, "gpu_backlog", False)
    before = len(router.asked)
    assert await spec.run() == SKIPPED and len(router.asked) == before


# ── The search index ──────────────────────────────────────────────

class FakeEmbedder:
    model = "qwen3-embedding:0.6b"

    def __init__(self, seed=1.0):
        self.seed, self.calls = seed, []

    async def texts(self, texts):
        self.calls.append(texts)
        return [[self.seed, 1.0] + [0.0] * (DIMENSIONS - 2) for _ in texts]


@pytest.fixture
def no_pgvector_needed(monkeypatch):
    """The index itself keeps plain arrays: only a search compares them in the database."""
    async def there(db, create=False):
        pass
    monkeypatch.setattr(embeddings, "require_pgvector", there)
    monkeypatch.setattr("src.semantic.index.require_pgvector", there)


async def test_a_changed_model_makes_every_vector_again(db, project, no_pgvector_needed):
    for text in ("Ask about seeds", "Water the beds", "Order straw"):
        await db.execute("insert into notes (id, project_id, content) values (gen_random_uuid(), "
                         "$1, $2)", project["id"], text)
    assert (await embeddings.refresh(FakeEmbedder())).indexed == 4  # the project itself too
    same = FakeEmbedder()
    assert (await embeddings.refresh(same)).indexed == 0 and len(same.calls) == 1
    changed = FakeEmbedder(seed=-1.0)
    assert (await embeddings.refresh(changed)).indexed == 4
    assert await db.fetchval("select count(*) from semantic_chunks where embedding[1] = -1") == 4
    assert (await embeddings.refresh(FakeEmbedder(seed=-1.0))).indexed == 0


async def test_a_long_index_goes_on_in_the_next_round(router, settings, card, monkeypatch):
    monkeypatch.setattr(settings, "semantic_search", True)
    monkeypatch.setattr(run, "INDEX_SECONDS", 0.05)

    async def long(embedder):
        await asyncio.sleep(60)
    monkeypatch.setattr(embeddings, "refresh", long)
    round_ = await run.run_round(settings)
    assert round_.notes == ["search index: not done yet, the next round goes on"]
    assert not run._tonight.indexed and round_.done


async def test_the_hourly_index_job_is_no_failure_meanwhile(db, settings, monkeypatch):
    monkeypatch.setattr(settings, "semantic_search", True)
    async with db.transaction():
        await db.execute("select pg_advisory_xact_lock(hashtext('apex.semantic_index'))")
        assert await semantic_job() == SKIPPED


async def test_vectors_still_to_be_made_again_are_not_compared(db, project, no_pgvector_needed):
    """Else a night that got halfway would throw away what it made."""
    for text in ("one", "two"):
        await db.execute("insert into notes (id, project_id, content) values (gen_random_uuid(), "
                         "$1, $2)", project["id"], text)
    await embeddings.refresh(FakeEmbedder())
    await db.execute("update semantic_chunks set content_hash = '' where content = 'one'")
    await db.execute("update semantic_chunks set embedding[1] = -1 where content <> 'one'")
    assert (await embeddings.refresh(FakeEmbedder(seed=-1.0))).indexed == 1


def test_alike():
    assert embeddings.alike([1, 0], [2, 0]) == 1
    assert embeddings.alike([1, 0], [0, 1]) == 0
    assert embeddings.alike([0, 0], [1, 1]) == embeddings.alike([1], [1, 1]) == 0


async def test_an_index_model_that_is_down_holds_up_nothing(db, project, router, settings, card,
                                                            monkeypatch, no_pgvector_needed):
    monkeypatch.setattr(settings, "semantic_search", True)

    for text in ("one", "two", "three"):
        await db.execute("insert into notes (id, project_id, content) values (gen_random_uuid(), "
                         "$1, $2)", project["id"], text)

    class Down(FakeEmbedder):
        async def texts(self, texts):
            self.calls.append(texts)
            raise ProviderError("embed returned 500")
    down = Down()
    monkeypatch.setattr(run.Embedder, "for_index", lambda settings: down)
    round_ = await run.run_round(settings)
    assert round_.notes == ["the search index's model: embed returned 500"]
    assert len(round_.done) == 2 * len(TYPES)
    await run.run_round(settings)
    calls = len(down.calls)
    await run.run_round(settings)
    assert len(down.calls) == calls  # left alone for the night


async def test_the_index_comes_first_and_once_a_night(db, project, router, settings, card, monkeypatch,
                                                      no_pgvector_needed):
    monkeypatch.setattr(settings, "semantic_search", True)
    await db.execute("insert into notes (id, project_id, content) values (gen_random_uuid(), $1, "
                     "'Ask about seeds')", project["id"])
    fake = FakeEmbedder()
    monkeypatch.setattr(run.Embedder, "for_index", lambda settings: fake)
    assert (await run.run_round(settings)).done[0] == "search index: 2 brought up to date"
    calls = len(fake.calls)
    await run.run_round(settings)
    assert len(fake.calls) == calls


# ── The page and the command ──────────────────────────────────────

async def test_the_page(db, client, anon, settings, router, card):
    assert (await anon.get("/api/costs/local-work")).status_code == 401
    await run.run_round(settings)
    body = (await client.get("/api/costs/local-work")).json()
    assert body["on"] and body["last_stopped"] is None and len(body["last_done"]) == 2 * len(TYPES)
    assert body["claude"] == {"on": False, "model": "claude-sonnet-5-6", "tonight_usd": 0,
                              "total_usd": 0, "night_limit_usd": 0.5, "total_limit_usd": 2}
    notes = next(kind for kind in body["kinds"] if kind["key"] == "notes")
    assert notes["summary"] == "qwen3:14b is still being tested: 1 of 3 rounds done."
    assert [m["model"] for m in notes["models"]] == [LOCAL, AGENT]
    assert notes["models"][0]["mark"] == 1


async def test_a_run_by_hand_keeps_to_the_off_switch(db, settings, router, card, capsys, monkeypatch):
    monkeypatch.setattr(settings, "gpu_backlog", False)
    monkeypatch.setattr(settings, "gpu_backlog_claude", True)
    assert await cli._main(["run"]) == 1
    shown = capsys.readouterr().out
    assert "off (GPU_BACKLOG=false)" in shown and "GPU_BACKLOG=true .venv/bin/python -m src.gpu_backlog run" in shown
    assert router.asked == []


def test_the_setting_in_front_of_the_command_counts_more_than_the_one_in_env(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("GPU_BACKLOG=false\n")
    monkeypatch.delenv("GPU_BACKLOG", raising=False)
    assert Settings(_env_file=env).gpu_backlog is False
    monkeypatch.setenv("GPU_BACKLOG", "true")
    assert Settings(_env_file=env).gpu_backlog is True


async def test_the_command(db, settings, router, card, capsys, monkeypatch):
    assert await cli._main(["run"]) == 0
    assert "All done." in capsys.readouterr().out
    assert await cli._main([]) == 0
    shown = capsys.readouterr().out
    assert "Claude: off (GPU_BACKLOG_CLAUDE). Spent $0.00 of $2.00 in all" in shown
    assert "Sorting notes: qwen3:14b on this PC gets 100%" in shown and "no job was moved" in shown

    assert await cli._main(["check"]) == 0
    assert "qwen3:14b: ok\ngpt-oss:20b: ok" in capsys.readouterr().out
    assert router.by("claude") == []
    assert await cli._main(["check", "--claude"]) == 1  # off
    assert "GPU_BACKLOG_CLAUDE is false" in capsys.readouterr().out
    monkeypatch.setattr(settings, "gpu_backlog_claude", True)
    assert await cli._main(["check", "--claude"]) == 0
    assert "claude-sonnet-5-6: ok, for $0.0016" in capsys.readouterr().out
    # The next check asks what isn't answered or on its way, then nothing at all
    await add_asked(db, JOB, JOB.samples[1], usd=None, said=None,
                    night=claude.night_of(cli.local_now(settings)))
    for _ in range(3):
        assert await cli._main(["check", "--claude"]) == 0
    capsys.readouterr()
    assert await cli._main(["check", "--claude"]) == 0
    assert "so it wasn't asked" in capsys.readouterr().out
    assert router.by("claude") == [f"notes/{s.key}" for s in JOB.samples if s is not JOB.samples[1]]
    before = len(router.asked)
    card[:] = [90.0]
    assert await cli._main(["check"]) == 1
    shown = capsys.readouterr().out
    assert "The GPU now: something else is using the GPU (90%)" in shown
    assert "qwen3:14b: not asked" in shown and len(router.asked) == before
    card[:] = [0.0, 0.0, 90.0]  # a game begins after the first model
    assert await cli._main(["check"]) == 1
    shown = capsys.readouterr().out
    assert "The GPU now: free\nqwen3:14b: ok\ngpt-oss:20b: not asked" in shown
    card[:] = [0.0]
    router.reply["agent"] = httpx.Response(401)
    assert await cli._main(["check"]) == 1
    assert "gpt-oss:20b: agent returned 401" in capsys.readouterr().out
