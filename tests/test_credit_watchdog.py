"""The credit watchdog (src/ledger/watchdog.py): what each project spends on each model against its
budget, the cheaper models it names (src/ledger/prices.py), its findings and Telegram messages, and
GET /api/costs/watchdog."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from src.config import Settings, get_settings
from src.ledger import prices, watchdog
from src.ledger.watchdog import APEX, ON_PLAN, OWN_KEY, Line, Watch
from src.telegram_bot import bot

KEY_ID = "apikey_01Rj2N8SVvo6BePZj99NhmiT"
SONNET, OPUS, HAIKU = "claude-sonnet-5-6", "claude-opus-5-6", "claude-haiku-5-5"
OLD_SONNET = "claude-sonnet-4-6"


# ── Prices ────────────────────────────────────────────────────────

@pytest.mark.parametrize("name, known_as", [
    ("claude-haiku-4-5-20251001", "claude-haiku-4-5"),
    ("claude-opus-5-6[1m]", OPUS),
    ("claude-sonnet-4-20250514", "claude-sonnet-4"), ("claude-opus-4-0", "claude-opus-4"),
    ("anthropic/claude-sonnet-5-6", SONNET),
    ("Claude-Sonnet-5-6 ", SONNET),
    ("grok", "grok"), ("", ""), (None, ""),
])
def test_model_names(name, known_as):
    assert prices.model_id(name) == known_as


def test_every_price_is_whole():
    for name, price in prices.PRICES.items():
        assert price.tier in prices.TIERS and name == prices.model_id(name)
        assert name.startswith((f"claude-{price.tier}", "claude-mythos"))
        # What share_left relies on when a report gives no tokens
        assert price.output == pytest.approx(5 * price.input)
        assert 0 < price.cache_read < price.input < price.cache_write < price.output
    assert set(prices.NEWEST) == set(prices.TIERS)
    assert all(prices.PRICES[name].tier == tier for tier, name in prices.NEWEST.items())


def test_what_tokens_cost():
    million = 1_000_000
    tokens = prices.Tokens(million, million, million, million)
    assert prices.cost(prices.PRICES[OPUS], [tokens]) == pytest.approx(4 + 20 + 0.2 + 5)
    # Haiku 5.5 costs five times as much for a long prompt; a model with one price doesn't
    long = prices.Tokens(input=million, long=True)
    assert prices.cost(prices.PRICES[HAIKU], [long]) == pytest.approx(0.5)
    assert prices.cost(prices.PRICES[OPUS], [long]) == pytest.approx(4)


def test_what_a_cheaper_model_leaves():
    assert prices.share_left(OPUS, SONNET) == pytest.approx(0.5)
    # A new tokenizer counts more tokens for the same text: $3 to $2 isn't a third less
    assert prices.share_left(OLD_SONNET, SONNET) == pytest.approx(2 * 1.3 / 3)
    # With the tokens known: mostly cache reads, where these two cost the same
    reads = [prices.Tokens(cache_read=1_000_000)]
    assert prices.share_left("claude-fable-5-2", OPUS, reads) == pytest.approx(1)
    # A prompt that is long only once the new tokenizer counts it has the long prompts' price then
    near = [prices.Tokens(input=1_000_000, long_recounted=True)]
    assert prices.share_left("claude-haiku-4-5", HAIKU, near) == pytest.approx(0.5 * 1.3)
    assert prices.share_left(SONNET, HAIKU, near) == pytest.approx(0.1 / 2)  # counted alike
    assert prices.share_left("grok", SONNET) is None
    assert prices.share_left(OPUS, "grok") is None


@pytest.mark.parametrize("name, routes", [
    ("claude-fable-5-1", ["claude-fable-5-2", OPUS]),
    ("claude-opus-4-8", [OPUS, SONNET]),
    (OPUS, [SONNET]),
    (OLD_SONNET, [SONNET, HAIKU]),
    ("claude-haiku-4-5", [HAIKU]),
    (HAIKU, []),
    ("grok", []),
])
def test_which_models_are_cheaper(name, routes):
    assert prices.cheaper(name) == routes


# ── Routes and words ──────────────────────────────────────────────

def line(model=OLD_SONNET, usd=8.0, source=OWN_KEY, provider="anthropic", **more):
    found = Line(model=model, provider=provider, source=source, usd=usd, **more)
    found.routes = watchdog.routes_for(found)
    return found


def test_routes_name_what_is_saved():
    sonnet, haiku = line().routes
    assert (sonnet.model, sonnet.saves_usd, sonnet.saves_pct) == (SONNET, 1.0667, 13.3)
    assert haiku.model == HAIKU and haiku.saves_usd == pytest.approx(8 * (1 - 0.13 / 3), abs=1e-3)
    assert "100,000 tokens" in haiku.note and sonnet.note is None


def test_small_savings_are_not_named():
    assert line(usd=0.5).routes[0].model == HAIKU  # 7 cents a month on Sonnet 5.6 isn't worth it
    assert line(usd=0.05).routes == []
    assert line(usd=0).routes == [] and line(usd=None).routes == []
    assert line(model=SONNET).routes[0].model == HAIKU


def test_only_apexs_own_calls_can_go_to_the_local_model():
    assert "qwen3:14b" not in [r.model for r in line().routes]
    local = line(model="some/hosted-model", provider="nvidia", source=APEX, usd=3).routes
    assert [(r.model, r.saves_usd, r.saves_pct) for r in local] == [("qwen3:14b", 3, 100)]
    assert line(model="grok", provider="xai", source=ON_PLAN).routes == []


class FakeProject:
    def __init__(self, key="DCL"):
        self.id, self.key, self.apex_id, self.name = uuid.uuid4(), key, "PRJ-1", key


def watch(*lines, budget=10.0, plan_budget=500.0, project=True, **more):
    return Watch(FakeProject() if project else None, budget, plan_budget, list(lines), **more)


@pytest.mark.parametrize("usd, budget, level", [
    (4.99, 10, None), (5, 10, 50), (7.999, 10, 50), (8, 10, 80), (10, 10, 100), (19.99, 10, 100),
    (20, 10, 200), (85, 10, 800),  # past the budget, each doubling
    (0, 10, None), (3, 0, None),  # a budget of 0 isn't watched
    (0, 0.004, None), (0.002, 0.004, 50),
    (3, 1e-7, None),  # nor one that rounds to nothing (and the doubling ends)
])
def test_levels(usd, budget, level):
    assert watch(line(usd=usd), budget=budget).level == level


def test_plan_use_is_never_spend():
    w = watch(line(usd=4), line(OPUS, usd=900, source=ON_PLAN))
    assert (w.paid_usd, w.plan_usd, w.level, w.over_plan_budget) == (4, 900, None, True)
    assert not watch(line(OPUS, usd=900, source=ON_PLAN), plan_budget=0).over_plan_budget


def test_the_finding_says_what_to_try():
    draft = watchdog.draft_of(watch(line(usd=8.1, runs=312), incomplete=True), watchdog.PAID,
                              "2026-12-30")
    assert draft.title == "Model spend at 81% of its $10.00 a month"
    assert (draft.type, draft.severity) == ("cost-reduction", "medium")
    assert "DCL paid $8.10" in draft.rationale and "isn't all read yet" in draft.rationale
    assert f"For {OLD_SONNET}, try {SONNET}: about $1.08 less a month" in draft.suggested_action
    assert "CREDIT_WATCHDOG_BUDGETS" in draft.suggested_action
    assert draft.signals == [f"$8.10 {OLD_SONNET} (its own API key; 312 requests)"]
    assert draft.expected_benefit == "About $1.08 less a month"
    assert draft.ref == "ledger credit-paid 80% of 10 2026-12-30"
    for budget in (0.01, 5.555, 20.5, 100_000):  # it reads back as the same budget
        ref = f"ledger credit-paid 80% of {watchdog.in_ref(budget)} 2026-12-30"
        assert float(watchdog.REF.match(ref)[3]) == budget
    assert watchdog.REF.match(draft.ref) and draft.ref.startswith(draft.family)


def test_a_finding_with_nothing_cheaper_says_so():
    draft = watchdog.draft_of(watch(line(HAIKU, usd=12)), watchdog.PAID, "2026-12-30")
    assert draft.severity == "high" and draft.expected_benefit is None
    assert "No cheaper Claude model is known" in draft.suggested_action
    # One that would save too little is known all the same
    little = watchdog.draft_of(watch(line(OPUS, usd=0.15), budget=0.1), watchdog.PAID, "2026-12-30")
    assert "would save next to nothing" in little.suggested_action
    # A model with no price isn't said to be the cheapest there is, nor unpriced calls to be free
    unknown = line("claude-unheard-of", usd=12, runs=9, unpriced=3)
    draft = watchdog.draft_of(watch(unknown), watchdog.PAID, "2026-12-30")
    assert "APEX has no price for claude-unheard-of" in draft.suggested_action
    assert "3 calls reported no cost" in draft.rationale


@pytest.mark.parametrize("level, budget, known_level, known_budget, dealt", [
    (80, 10, 80, 10, True), (50, 10, 80, 10, True), (100, 10, 80, 10, False),
    (80, 20, 80, 10, False),   # a raised budget: more dollars
    (100, 10, 80, 20, False),  # a lowered one: fewer, but over it now
    (80, 9, 80, 10, False),    # a lowered one, at the same percent of it
    (80, 5.555, 80, 5.555, True),
    (50, 20, 100, 10, True),
])
def test_what_was_said_covers(level, budget, known_level, known_budget, dealt):
    assert watchdog.dealt_with(level, budget, known_level, known_budget) is dealt


def test_plan_findings_need_a_cheaper_model():
    opus = line(OPUS, usd=900, source=ON_PLAN)
    draft = watchdog.draft_of(watch(opus), watchdog.PLAN, "2026-12-30")
    assert draft.severity == "low" and "Nothing extra was paid" in draft.rationale
    assert f"{SONNET}: about 50% less of the plan" in draft.suggested_action
    grok = line("grok", usd=900, source=ON_PLAN, provider="xai")
    assert watchdog.draft_of(watch(grok), watchdog.PLAN, "2026-12-30") is None
    assert watchdog.draft_of(watch(project=False), watchdog.PAID, "2026-12-30") is None


def test_the_telegram_message():
    text = watchdog.message(watch(line(usd=8.1)))
    assert text == (f"💸 DCL has used $8.10 of $10.00 a month on models (81%). Most: {OLD_SONNET} "
                    f"$8.10. {SONNET} instead of {OLD_SONNET}: about $1.08 less a month.")
    # A saving that holds for short prompts only says so, in the finding too
    haiku = watch(line("claude-haiku-4-5", usd=8.1))
    assert "less a month (for prompts up to 100,000 tokens)." in watchdog.message(haiku)
    benefit = watchdog.draft_of(haiku, watchdog.PAID, "2026-12-30").expected_benefit
    assert benefit == "About $7.05 less a month (for prompts up to 100,000 tokens)"
    assert watchdog.message(watch(line(usd=8.1), project=False)).startswith(
        "💸 Shared model calls have used")


# ── Settings ──────────────────────────────────────────────────────

def test_budgets_are_read():
    s = Settings(credit_watchdog_budgets=" DCL=20, GGD=2.50 ")
    assert s.credit_budgets == {"DCL": 20, "GGD": 2.5}
    assert watchdog.budget_for(s, "DCL") == 20
    assert watchdog.budget_for(s, "VLF") == watchdog.budget_for(s, None) == 5
    assert Settings().credit_budgets == {}
    assert Settings(credit_watchdog_budgets="DCL=100000").credit_budgets == {"DCL": 100_000}


@pytest.mark.parametrize("values", [
    {"credit_watchdog_budgets": "DCL"}, {"credit_watchdog_budgets": "dcl=5"},
    {"credit_watchdog_budgets": "DCL=-5"}, {"credit_watchdog_budgets": "DCL=nan"},
    {"credit_watchdog_budgets": "DCL=5,DCL=6"}, {"credit_watchdog_budget": -1},
    {"credit_watchdog_budgets": "DCL=100000.01"},
    {"credit_watchdog_budget": float("nan")}, {"credit_watchdog_plan_budget": float("inf")},
])
def test_bad_budgets_are_refused(values):
    with pytest.raises(ValidationError):
        Settings(**values)


# ── From the database ─────────────────────────────────────────────

@pytest.fixture
def set_up(monkeypatch):
    """Budgets and targets for one test, and Telegram answered here: sent holds the messages."""
    current = get_settings()
    values = {"credit_watchdog": True, "credit_watchdog_budget": 5.0,
              "credit_watchdog_budgets": "DCL=10", "credit_watchdog_plan_budget": 500.0,
              "anthropic_cost_targets": f"DCL={KEY_ID}"}
    sent = []

    async def send(text):
        sent.append(text)
        return send.works
    send.works = True
    monkeypatch.setattr(watchdog, "_send", send)

    def apply(**more):
        for name, value in {**values, **more}.items():
            monkeypatch.setattr(current, name, value)
        return sent
    apply.send = send
    apply()
    return apply


async def new_project(client, name="DIY Cutlist", key="DCL"):
    res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key})
    assert res.status_code == 201, res.text
    return uuid.UUID(res.json()["id"])


async def add_run(db, project_id=None, model="big/hosted", cost=1.0, provider="nvidia",
                  routing_class="1.5", task="scout.research", days_ago=1):
    await db.execute(
        "insert into model_runs (id, project_id, task_type, model, provider, routing_class, "
        "cost_usd, status, created_at) values ($1, $2, $3, $4, $5, $6, $7, 'ok', $8)",
        uuid.uuid4(), project_id, task, model, provider, routing_class, cost,
        datetime.now(timezone.utc) - timedelta(days=days_ago))


async def set_spend(db, project_id, amount, model=OLD_SONNET, read=True):
    """What the project's own key cost yesterday, by Anthropic's report, read up to today."""
    today = datetime.now(timezone.utc).date()
    await db.execute("delete from api_spend_days where project_id = $1 and model = $2",
                     project_id, model)
    await db.execute(
        "insert into api_spend_days (id, project_id, source, target, day, model, amount_usd, "
        "requests, read_at) values ($1, $2, 'anthropic', $3, $4, $5, $6, 40, now())",
        uuid.uuid4(), project_id, KEY_ID, today - timedelta(days=1), model, amount)
    if read:
        await db.execute(
            "insert into api_spend_reads (project_id, source, target, read_from, read_to, read_at) "
            "values ($1, 'anthropic', $2, $3, $4, now()) on conflict do nothing",
            project_id, KEY_ID, today - timedelta(days=60), today)


async def add_tokens(db, project_id, model=OPUS, input=0, output=0, cache_read=0, days_ago=1,
                     origin="other"):
    await db.execute(
        "insert into claude_log_messages (key, session_id, project_id, origin, model, at, "
        "input_tokens, output_tokens, cache_read_tokens) values ($1, 's1', $2, $8, $3, $4, "
        "$5, $6, $7)", uuid.uuid4().hex, project_id, model,
        datetime.now(timezone.utc) - timedelta(days=days_ago), input, output, cache_read, origin)


async def report(client):
    res = await client.get("/api/costs/watchdog")
    assert res.status_code == 200, res.text
    return res.json()


async def look(now=None):
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        return await watchdog.look(db, now)


async def findings(db):
    return await db.fetch("select * from recommendations order by created_at, title")


async def test_the_report_has_the_costs_pages_figures(client, db, set_up):
    dcl = await new_project(client)
    await set_spend(db, dcl, 8.1)
    await add_run(db, dcl, cost=0.4)
    await add_run(db, dcl, cost=0.2, task="idea.spec")
    await add_run(db, cost=1.5)                         # no project
    await add_run(db, dcl, cost=50, days_ago=31)        # before the month
    await add_run(db, dcl, model="grok", provider="xai", routing_class="plan", cost=2)
    body = await report(client)
    costs = (await client.get("/api/costs?days=30")).json()
    row, shared = body["projects"]
    assert row["project"]["key"] == "DCL" and shared["project"] is None
    assert row["paid_usd"] == pytest.approx(8.7) == costs["projects"][0]["model_paid_usd"]
    assert row["plan_usd"] == 2 == costs["projects"][0]["model_plan_usd"]
    assert shared["paid_usd"] == 1.5 == costs["totals"]["shared_model_paid_usd"]
    assert (row["budget_usd"], row["percent"], row["level"]) == (10, 87, 80)
    assert (shared["budget_usd"], shared["percent"], shared["level"]) == (5, 30, None)
    own, apex, grok = row["models"]
    assert (own["model"], own["source"], own["runs"]) == (OLD_SONNET, "api-key", 40)
    assert [r["model"] for r in own["routes"]] == [SONNET, HAIKU]
    assert (apex["source"], apex["usd"], apex["runs"]) == ("apex", 0.6, 2)
    assert [r["model"] for r in apex["routes"]] == ["qwen3:14b"]
    assert (grok["source"], grok["routes"]) == ("plan", [])
    assert row["suggestion"].startswith(f"For {OLD_SONNET}, try {SONNET}")
    assert body["levels"] == [100, 80, 50] and body["on"] is True


async def test_claude_code_is_valued_once_from_its_logs(client, db, set_up):
    apx = await new_project(client, "APEX", "APX")
    await add_tokens(db, apx, OPUS, input=1_000_000, output=100_000, origin="worker")
    await add_tokens(db, apx, HAIKU, input=50_000)
    await add_tokens(db, apx, HAIKU, input=50_000, cache_read=60_000)  # a long prompt
    await add_tokens(db, apx, "claude-unheard-of", input=10)
    await add_tokens(db, None, OPUS, input=1_000_000)
    # The worker's run is in the logs too
    await add_run(db, apx, model=OPUS, provider="anthropic", routing_class="plan", cost=30,
                  task="forge.build")
    apex_row, other = (await report(client))["projects"]
    models = {m["model"]: m for m in apex_row["models"]}
    assert models[OPUS]["usd"] == pytest.approx(6) and models[OPUS]["tokens"] == 1_100_000
    assert models[HAIKU]["usd"] == pytest.approx(0.005 + 0.025 + 0.003)
    assert models["claude-unheard-of"]["usd"] is None
    assert apex_row["plan_usd"] == pytest.approx(6.033) and apex_row["paid_usd"] == 0
    assert other["project"] is None and other["plan_usd"] == 4


async def test_without_the_logs_the_workers_own_figures_count(client, db, set_up):
    apx = await new_project(client, "APEX", "APX")
    await add_run(db, apx, model=OPUS, provider="anthropic", routing_class="plan", cost=30,
                  task="forge.build")
    (row,) = (await report(client))["projects"]
    assert row["plan_usd"] == 30 and row["models"][0]["routes"][0]["saves_usd"] == 15
    # Nor does anything else in the logs stand in for the run: the worker's of weeks ago or for
    # another project, or a session of Hunter's at the time
    dcl = await new_project(client)
    await add_tokens(db, apx, days_ago=20, origin="worker")
    await add_tokens(db, apx, days_ago=0.5, origin="worker")
    await add_tokens(db, dcl, origin="worker")
    await add_tokens(db, apx)
    rows = {p["project"]["key"]: p for p in (await report(client))["projects"] if p["project"]}
    assert rows["APX"]["plan_usd"] == 30


@pytest.mark.parametrize("known", [True, False])
async def test_a_long_run_is_found_in_the_logs(client, db, set_up, known):
    """Its answers lie between its start and its end, when it was logged. From a worktree the logs
    could give no project, the run's own figure counts, for its project."""
    apx = await new_project(client, "APEX", "APX")
    await add_run(db, apx, model=OPUS, provider="anthropic", routing_class="plan", cost=30,
                  task="forge.build")
    await add_tokens(db, apx if known else None, OPUS, input=1_000_000, days_ago=1 + 1 / 24,
                     origin="worker")
    assert sum(p["plan_usd"] for p in (await report(client))["projects"]) == 34
    await db.execute("update model_runs set duration_ms = 2 * 3600 * 1000")
    (row,) = (await report(client))["projects"]
    assert row["project"]["key"] == "APX" and row["plan_usd"] == (4 if known else 30)


async def test_tokens_that_save_nothing_name_no_model(client, db, set_up):
    """What the tokens say stands: the prices alone would call this work half as dear on Opus."""
    apx = await new_project(client, "APEX", "APX")
    await add_tokens(db, apx, "claude-fable-5-2", input=100_000, output=10_000,
                     cache_read=100_000_000)
    ((model,),) = [p["models"] for p in (await report(client))["projects"]]
    assert model["usd"] == pytest.approx(21.2) and model["routes"] == []


async def test_a_cost_that_is_no_number_counts_as_unpriced(client, db, set_up):
    dcl = await new_project(client)
    await add_run(db, dcl, cost=2)
    await add_run(db, dcl, cost=None)
    await add_run(db, dcl, cost=float("nan"))
    ((model,),) = [p["models"] for p in (await report(client))["projects"] if p["project"]]
    assert (model["usd"], model["runs"], model["unpriced"]) == (2, 3, 2)


async def test_a_budget_for_no_project_is_said(client, db, set_up, caplog):
    set_up(credit_watchdog_budgets="DCL=10,DCX=4")
    await new_project(client)
    await look()
    assert "names no live project: DCX" in caplog.text


async def test_a_deleted_projects_calls_are_shared(client, db, set_up):
    gone = await new_project(client, "Old", "OLD")
    await add_run(db, gone, cost=2)
    await add_tokens(db, gone, OPUS, input=1_000_000)
    await db.execute("update projects set deleted_at = now() where id = $1", gone)
    (row,) = (await report(client))["projects"]
    assert row["project"] is None and (row["paid_usd"], row["plan_usd"]) == (2, 4)


async def test_the_report_needs_a_login(anon):
    assert (await anon.get("/api/costs/watchdog")).status_code == 401


async def test_a_finding_and_a_message_at_80_percent(client, db, set_up):
    sent = set_up()
    dcl = await new_project(client)
    await set_spend(db, dcl, 8.1)
    result = await look()
    assert result.findings["made"] == 1 and result.told == ["DCL"]
    (f,) = await findings(db)
    assert (f["project_id"], f["severity"], f["status"]) == (dcl, "medium", "new")
    assert len(sent) == 1 and "DCL has used $8.10" in sent[0]
    req = await db.fetchrow("select * from approval_requests")
    assert (req["type"], req["level"], req["outcome"]) == ("ledger.track.credit", "L4", "ok")
    event = await db.fetchrow("select * from events where kind = 'finding.created'")
    assert (event["source"], event["module"]) == ("credit-watchdog", "ledger")
    # An hour later nothing new is said, and the figure is kept up to date
    await set_spend(db, dcl, 8.4)
    result = await look()
    assert result.findings["updated"] == 1 and result.told == [] and len(sent) == 1
    # The next threshold is news again, on the same finding
    await set_spend(db, dcl, 10.2)
    result = await look()
    assert result.told == ["DCL"] and len(sent) == 2 and "(102%)" in sent[1]
    (f,) = await findings(db)
    assert f["severity"] == "high"


async def test_half_a_budget_is_a_finding_only(client, db, set_up):
    sent = set_up()
    await set_spend(db, await new_project(client), 5.5)
    result = await look()
    assert result.findings["made"] == 1 and not sent
    assert (await findings(db))[0]["severity"] == "low"


async def test_back_under_the_thresholds_the_finding_goes_quiet(client, db, set_up):
    dcl = await new_project(client)
    await set_spend(db, dcl, 8.1)
    await look()
    await set_spend(db, dcl, 1)
    result = await look()
    (f,) = await findings(db)
    assert result.findings["quieted"] == 1 and f["severity"] == "low"
    assert f["rationale"].startswith("Not at a threshold at the last look")
    await set_spend(db, dcl, 8.1)
    assert (await look()).findings["updated"] == 1
    assert (await findings(db))[0]["severity"] == "medium"


async def test_spend_not_all_read_never_looks_like_a_drop(client, db, set_up):
    dcl = await new_project(client)
    await set_spend(db, dcl, 8.1)
    await look()
    today = datetime.now(timezone.utc).date()
    await db.execute("update api_spend_reads set read_to = $1", today - timedelta(days=4))
    await set_spend(db, dcl, 1, read=False)
    result = await look()
    assert result.findings["quieted"] == 0
    (row,) = (await report(client))["projects"]
    assert row["incomplete"] is True
    # Nor does a part of it bring a finding down a level
    await set_spend(db, dcl, 5.5, read=False)
    await look()
    (f,) = await findings(db)
    assert f["severity"] == "medium" and "81%" in f["title"]
    # A report that can't be read for a week isn't waited for: what is known is said
    await db.execute("update api_spend_reads set read_to = $1", today - timedelta(days=8))
    await look()
    (f,) = await findings(db)
    assert f["severity"] == "low" and "55%" in f["title"]
    assert "isn't all read yet" in f["rationale"]


async def test_spend_that_is_never_read_holds_no_finding(client, db, set_up):
    """A project on the Anthropic API with no target named: its report is never read."""
    set_up(anthropic_cost_targets="")
    dcl = await new_project(client)
    vendor = uuid.uuid4()
    await db.execute("insert into ledger_vendors (id, name, category, status) values "
                     "($1, 'Anthropic API', 'ai', 'active')", vendor)
    await db.execute("insert into ledger_dependencies (id, vendor_id, project_id, status) values "
                     "($1, $2, $3, 'in-use')", uuid.uuid4(), vendor, dcl)
    await add_run(db, dcl, cost=8.1)
    await look()
    await db.execute("update model_runs set cost_usd = 1")
    assert (await look()).findings["quieted"] == 1
    (row,) = (await report(client))["projects"]
    assert row["incomplete"] is True
    # Nor do the shared calls wait for a deleted project's
    await db.execute("update projects set deleted_at = now()")
    await add_run(db, cost=1)
    (row,) = (await report(client))["projects"]
    assert row["project"] is None and row["incomplete"] is False


async def test_a_rejected_finding_stays_rejected_until_the_next_threshold(client, db, set_up):
    sent = set_up()
    dcl = await new_project(client)
    await set_spend(db, dcl, 5.5)
    await look()
    await db.execute("update recommendations set status = 'rejected', reviewed_at = now()")
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    assert (await look(later)).findings["made"] == 0 and len(await findings(db)) == 1
    await set_spend(db, dcl, 8.2)
    result = await look(later)
    assert result.findings["made"] == 1 and result.told == ["DCL"] and len(sent) == 1
    # Rejected at 80%: quiet in Telegram too, and back at 55% nothing is made again
    await db.execute("update recommendations set status = 'rejected', reviewed_at = now()")
    await db.execute("delete from approval_requests")
    assert (await look(later)).told == []
    await set_spend(db, dcl, 5.5)
    assert (await look(later)).findings["made"] == 0


async def test_runaway_spend_is_news_even_after_a_rejection_at_the_budget(client, db, set_up):
    sent = set_up()
    dcl = await new_project(client)
    await set_spend(db, dcl, 10.2)
    await look()
    await db.execute("update recommendations set status = 'rejected', reviewed_at = now()")
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    await set_spend(db, dcl, 19)
    assert (await look(later)).findings["made"] == 0 and len(sent) == 1
    await set_spend(db, dcl, 500)
    result = await look(later)
    assert result.findings["made"] == 1 and result.told == ["DCL"] and "(5000%)" in sent[1]


async def test_a_lowered_budget_is_news(client, db, set_up):
    sent = set_up(credit_watchdog_budgets="DCL=20")
    await set_spend(db, await new_project(client), 16.5)
    assert (await look()).told == ["DCL"]
    set_up(credit_watchdog_budgets="DCL=10")
    assert (await look()).told == ["DCL"] and "(165%)" in sent[1]
    assert (await look()).told == []


async def test_a_lowered_budget_is_news_at_the_same_percent(client, db, set_up):
    sent = set_up()
    await set_spend(db, await new_project(client), 8.1)
    await look()
    await db.execute("update recommendations set status = 'rejected', reviewed_at = now()")
    assert (await look()).findings["made"] == 0
    set_up(credit_watchdog_budgets="DCL=9")
    result = await look(datetime.now(timezone.utc) + timedelta(hours=1))
    assert result.findings["made"] == 1 and result.told == ["DCL"] and "(90%)" in sent[1]


async def test_a_closed_finding_never_hides_the_open_one(client, db, set_up):
    """All in one day: rejected at 55%, a new one at 105%, and back to 55%."""
    dcl = await new_project(client)
    start = datetime.now(timezone.utc)
    await set_spend(db, dcl, 5.5)
    await look(start)
    await db.execute("update recommendations set status = 'rejected', reviewed_at = now()")
    await set_spend(db, dcl, 10.5)
    await look(start + timedelta(hours=1))
    await set_spend(db, dcl, 5.5)
    result = await look(start + timedelta(hours=2))
    assert result.findings["updated"] == 1 and result.findings["left"] == 0
    rows = await findings(db)
    assert [(r["status"], r["severity"]) for r in rows] == [("rejected", "low"), ("new", "low")]


async def test_a_finding_marked_done_comes_back_after_a_month(client, db, set_up):
    dcl = await new_project(client)
    await set_spend(db, dcl, 5.5)
    await look()
    await db.execute("update recommendations set status = 'done', reviewed_at = now()")
    assert (await look()).findings["made"] == 0
    # As if it all happened a month ago: its ref holds the day it was made
    await db.execute(
        "update recommendations set reviewed_at = now() - interval '31 days', supporting_signals = "
        "array_remove(supporting_signals, supporting_signals[array_upper(supporting_signals, 1)]) "
        "|| 'Source: ledger credit-paid 50% of 10.00 2026-01-02'::text")
    assert (await look()).findings["made"] == 1


async def test_shared_calls_have_a_message_and_no_finding(client, db, set_up):
    sent = set_up()
    await add_run(db, cost=5)
    result = await look()
    assert result.told == ["shared"] and "Shared model calls" in sent[0]
    assert await findings(db) == []


async def test_a_message_that_failed_goes_out_next_time(client, db, set_up):
    sent = set_up()
    set_up.send.works = False
    dcl = await new_project(client)
    await set_spend(db, dcl, 8.1)
    assert (await look()).unsent == ["DCL"]
    set_up.send.works = True
    await set_spend(db, dcl, 8.4)
    assert (await look()).told == ["DCL"]
    assert len(sent) == 2 and "$8.40" in sent[1]  # today's figure
    assert await db.fetchval("select count(*) from approval_requests") == 1
    assert "$8.40" in await db.fetchval("select description from approval_requests")


async def test_a_late_message_about_less_doesnt_count_as_the_one_about_more(client, db, set_up):
    sent = set_up()
    set_up.send.works = False
    dcl = await new_project(client)
    await set_spend(db, dcl, 10.2)
    await look()  # 102%, never sent
    set_up.send.works = True
    await set_spend(db, dcl, 8.5)
    assert (await look()).told == ["DCL"] and "(85%)" in sent[-1]
    await set_spend(db, dcl, 10.5)
    assert (await look()).told == ["DCL"] and "(105%)" in sent[-1]


async def test_what_was_told_isnt_told_again_after_one_that_failed(client, db, set_up):
    """80% was told, 100% couldn't be, and it is 80% again: nothing new, until it is 100% again."""
    sent = set_up()
    dcl = await new_project(client)
    await set_spend(db, dcl, 8.1)
    assert (await look()).told == ["DCL"]
    set_up.send.works = False
    await set_spend(db, dcl, 10.2)
    assert (await look()).unsent == ["DCL"]
    set_up.send.works = True
    await set_spend(db, dcl, 8.1)
    result = await look()
    assert result.told == result.unsent == [] and len(sent) == 2
    await set_spend(db, dcl, 10.2)
    assert (await look()).told == ["DCL"] and "(102%)" in sent[-1]


async def test_a_pause_holds_an_unsent_message(client, db, set_up):
    sent = set_up()
    set_up.send.works = False
    await set_spend(db, await new_project(client), 8.1)
    await look()
    set_up.send.works = True
    await db.execute("insert into control_state (id, paused) values (1, true) "
                     "on conflict (id) do update set paused = true")
    assert (await look()).waiting == ["DCL"] and len(sent) == 1
    await db.execute("update control_state set paused = false")
    assert (await look()).told == ["DCL"] and len(sent) == 2


async def test_while_apex_is_paused_the_message_waits_for_an_ok(client, db, set_up):
    sent = set_up()
    await set_spend(db, await new_project(client), 8.1)
    await db.execute("insert into control_state (id, paused) values (1, true) "
                     "on conflict (id) do update set paused = true")
    assert (await look()).waiting == ["DCL"]
    assert (await look()).waiting == ["DCL"] and not sent
    assert await db.fetchval("select count(*) from approval_requests") == 1
    # At the next threshold the one that waits is withdrawn for a new one
    await set_spend(db, await db.fetchval("select id from projects"), 10.4)
    assert (await look()).waiting == ["DCL"]
    rows = await db.fetch("select status, title from approval_requests order by number")
    assert [r["status"] for r in rows] == ["cancelled", "pending"] and "104%" in rows[1]["title"]
    await db.execute("delete from approval_requests where status = 'cancelled'")
    # Expired before Austin's notice went out: filed again. After it: he knows
    await db.execute("update approval_requests set status = 'expired'")
    assert (await look()).waiting == ["DCL"]
    await db.execute("update approval_requests set status = 'expired', telegram_message_id = '7'")
    result = await look()
    assert (result.waiting, result.told) == ([], []) and not sent


async def test_plan_use_is_one_low_finding_and_no_message(client, db, set_up):
    sent = set_up(credit_watchdog_plan_budget=5.0)
    apx = await new_project(client, "APEX", "APX")
    await add_tokens(db, apx, OPUS, input=1_000_000, output=100_000)
    assert (await look()).findings["made"] == 1 and not sent
    (f,) = await findings(db)
    assert f["severity"] == "low" and f["title"] == "Plan use worth $5.00+ a month at list price"
    assert (await look()).findings["unchanged"] == 1


async def test_without_telegram_nothing_is_filed(client, db, set_up, monkeypatch):
    monkeypatch.setattr(get_settings(), "telegram_bot_token", "")
    await set_spend(db, await new_project(client), 8.1)
    result = await look()
    assert result.findings["made"] == 1
    assert await db.fetchval("select count(*) from approval_requests") == 0


async def test_the_job(client, db, set_up):
    await set_spend(db, await new_project(client), 8.1)
    set_up(credit_watchdog=False)
    assert await watchdog.run_job() == "skipped" and await findings(db) == []
    set_up()
    set_up.send.works = False
    with pytest.raises(watchdog.MessagesNotSent, match="DCL"):  # the run counts as failed
        await watchdog.run_job()
    assert len(await findings(db)) == 1  # which is saved all the same
    set_up.send.works = True
    assert await watchdog.run_job() is None


async def test_by_hand_it_only_prints(client, db, set_up, capsys):
    from src.ledger.__main__ import watchdog as by_hand
    sent = set_up()
    await set_spend(db, await new_project(client), 8.1)
    assert await by_hand() == 0
    out = capsys.readouterr().out
    assert "DCL: $8.10 paid, 81% of its $10.00 budget" in out and f"{SONNET}: 13% less" in out
    assert not sent and await findings(db) == []


# ── /costs ────────────────────────────────────────────────────────

async def test_costs_in_telegram_names_the_full_budgets(client, db, set_up):
    dcl = await new_project(client)
    await set_spend(db, dcl, 1)
    assert "every project is under 50% of its budget" in bot.budgets_text(await report(client))
    await set_spend(db, dcl, 8.1)
    text = bot.budgets_text(await report(client))
    assert "DCL: $8.10 of $10.00 (81%)" in text
    assert f"try {SONNET} for {OLD_SONNET}: about $1.08 less a month" in text
    # What a saving holds for is said, and a project that isn't watched isn't called fine
    await set_spend(db, dcl, 0)
    await set_spend(db, dcl, 8.1, model="claude-haiku-4-5")
    assert "less a month (for prompts up to 100,000 tokens)" in bot.budgets_text(await report(client))
    set_up(credit_watchdog_budgets="DCL=0")
    assert "every project with a budget is under 50% of it" in bot.budgets_text(await report(client))
    set_up()
    await db.execute("delete from api_spend_days where model = 'claude-haiku-4-5'")
    # Spend that isn't read yet is never called fine
    await set_spend(db, dcl, 1)
    await db.execute("delete from api_spend_reads")
    text = bot.budgets_text(await report(client))
    assert "DCL: $1.00 of $10.00 (10%) so far (not all read yet)" in text
    assert "every project" not in text
