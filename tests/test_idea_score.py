"""Idea scores: the rules (src/idea_rules.py), the idea-scores job (src/idea_score.py) and
/api/ideas/{id}/score."""
import json
import uuid

import pytest

from src import approvals, idea_score
from src import idea_rules as rules
from tests.test_approvals import told  # noqa: F401 (fixture)
from tests.test_austin_projects import apx, bot, send  # noqa: F401 (fixtures)
from tests.test_projects import NOWHERE

TITLE = "Quote tracker"
TEXT = ("Track machine shop quotes in one place. Every quote gets a reminder after three days, and "
        "the shop sees which customers never answer. A spreadsheet test takes one weekend.")
QUOTE = "a reminder after three days"


def values(value=7, **others) -> dict:
    """One value for every factor, or others by name."""
    return {f.id: others.get(f.id, value) for f in rules.FACTORS}


def answer(given: dict, quote=QUOTE) -> str:
    return json.dumps({"factors": {
        name: {"value": value, "reason": f"About {name}.", "quote": quote if value else ""}
        for name, value in given.items()}})


def suggested(given: dict) -> dict:
    return {name: {"value": value, "reason": f"About {name}", "quote": QUOTE}
            for name, value in given.items()}


def intake(status="done", **fields) -> str:
    """clarification_state as idea intake writes it."""
    return json.dumps({"status": status, "fields": fields, "questions": [
        {"field": "earning", "text": "Who would pay forty dollars?", "state": "open", "sent": True}]})


def judge(given: dict, own: dict | None = None) -> rules.Judged:
    return rules.judge(suggested(given), own or {})


@pytest.fixture(autouse=True)
def no_telegram(told):  # noqa: F811
    """No test here sends a real message: what Austin would say is in told."""


class FakeModel:
    def __init__(self, *answers, fail=None):
        self.answers, self.fail, self.calls = list(answers), fail, []

    async def complete(self, system, user, *, task_type, sensitive, **_):
        self.calls.append((user, task_type, sensitive))
        if self.fail:
            raise self.fail
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def sessions():
    from src.db.session import AsyncSessionLocal
    return AsyncSessionLocal


async def run(model) -> None:
    await idea_score.score_ideas(sessions(), model)


@pytest.fixture
async def idea(client):
    res = await client.post("/api/ideas", json={"title": TITLE, "raw_description": TEXT})
    return res.json()


async def score_of(client, idea) -> dict:
    res = await client.get(f"/api/ideas/{idea['id']}/score")
    assert res.status_code == 200, res.text
    return res.json()


def factor(score: dict, name: str) -> dict:
    return next(f for f in score["factors"] if f["id"] == name)


# ── The rules ─────────────────────────────────────────────────────

def test_ten_factors_whose_weights_make_100():
    assert len(rules.FACTORS) == len(rules.BY_ID) == 10 and rules.ALL == 100


@pytest.mark.parametrize("given, total, recommendation", [
    (values(10), 100, "build now"),
    (values(1), 10, "reject"),
    (values(6), 60, "research more"),
    (values(6, cost_to_validate=4), 58, "backlog"),  # in the middle, and no cheap test
    (values(4), 40, "backlog"),
    (values(3), 30, "reject"),
    # 62.5 is rounded up, and at the limit it is built
    (values(6, monetization=8, code_reuse=5), 63, "build now"),
    (values(6, personal_fit=8), 62, "build now"),
])
def test_the_total_is_the_weighted_average(given, total, recommendation):
    result = judge(given)
    assert (result.total, result.recommendation) == (total, recommendation)
    assert (result.low, result.high) == (total, total)


def test_a_heavier_factor_counts_for_more():
    assert judge(values(5, monetization=9)).total > judge(values(5, code_reuse=9)).total


def test_what_is_not_known_is_left_out_and_never_a_middling_value():
    result = judge(values(8, monetization=None))
    assert (result.total, result.low, result.high) == (80, 70, 83)
    assert result.recommendation == "build now"  # even with the worst value for it
    assert "Not known: monetization likelihood. Depending on that it lands between 70 and 83." in (
        result.explanation)


def test_what_is_not_known_comes_first_when_it_could_change_the_answer():
    result = judge(values(7, monetization=None))
    assert (result.total, result.recommendation) == (70, "research more")
    assert rules.next_step(result, "abc123", False) == "Find out first: Who would pay for it, and for what?"


def test_too_little_gives_no_score_only_what_is_missing():
    result = judge(values(9, monetization=None, distribution=None, maintenance=None))
    assert (result.total, result.recommendation, result.state) == (None, None, "too-little")
    assert result.explanation.startswith("Too little to go on for a score: only 60 of the 100")
    assert "monetization likelihood, distribution potential and maintenance burden" in result.explanation
    # Known by 70 of the weight is enough
    assert judge(values(9, monetization=None, distribution=None)).total == 90


def test_the_explanation_names_what_speaks_for_and_against_it():
    said = judge(values(6, distribution=9, monetization=2)).explanation
    assert "Most for it: Distribution potential 9 (About distribution)" in said
    assert "Most against it: Monetization likelihood 2 (About monetization)" in said


def test_the_next_step_follows_the_recommendation():
    assert rules.next_step(judge(values(9)), "abc123", False).startswith("/build abc123 in Telegram")
    assert "is ready: /build abc123" in rules.next_step(judge(values(9)), "abc123", True)
    assert rules.next_step(judge(values(6)), "abc123", False).startswith("Test it before building")
    unsure = judge(values(5, monetization=6, distribution=6, personal_fit=6, code_reuse=None))
    assert (unsure.low, unsure.high, unsure.recommendation) == (52, 57, "research more")
    assert rules.next_step(unsure, "abc123", False).startswith("Test it before building")
    costly = judge(values(6, cost_to_validate=4))
    assert "isn't cheap (cost to validate 4)" in rules.next_step(costly, "abc123", False)
    unknown_test = judge(values(5, monetization=6, distribution=6, cost_to_validate=None))
    assert "Find out first: What is the cheapest way" in rules.next_step(unknown_test, "abc123", False)
    held_back = judge(values(5, distribution=1))
    assert held_back.recommendation == "backlog"
    assert "Distribution potential holds it back most" in rules.next_step(held_back, "abc123", False)
    assert rules.next_step(judge(values(2)), "abc123", False).startswith("Let it go")
    # What isn't known can't change these any more, so there is nothing to find out
    assert rules.next_step(judge(values(2, code_reuse=None)), "abc123", False).startswith("Let it go")
    assert rules.next_step(judge(values(9, code_reuse=None)), "abc123", False).startswith("/build")


def test_two_bands_with_the_same_answer_leave_nothing_to_find_out():
    """No cheap test: from 40 and from 50 both say backlog, so the missing factor can't change it."""
    either = judge(values(5, distribution=6, cost_to_validate=4, code_reuse=None))
    assert (either.low, either.high, either.recommendation) == (49, 53, "backlog")
    assert rules.next_step(either, "abc123", False).startswith("Keep it for later")
    # With a cheap one they differ
    assert judge(values(5, distribution=6, cost_to_validate=5, code_reuse=None)).recommendation == "research more"


def test_hunters_value_counts_and_keeps_the_suggestion_beside_it():
    own = {"monetization": {"value": 2, "reason": "Nobody pays", "at": "x"}}
    result = judge(values(7), own)
    mine = next(v for v in result.factors if v.factor.id == "monetization")
    assert (mine.value, mine.by, mine.suggested, mine.reason) == (2, "hunter", 7, "Nobody pays")
    assert result.total == 63  # 62.5


def test_a_breakdown_edited_by_hand_never_breaks_the_score():
    result = rules.judge({"monetization": "9", "distribution": {"value": 11}, "x": 1},
                         {"complexity": {"value": True}, "maintenance": {"value": 4, "reason": 5}})
    assert [v.factor.id for v in result.factors if v.value is not None] == ["maintenance"]


# ── What the model says is checked ────────────────────────────────

def test_a_quote_in_many_parts_is_looked_for_quickly():
    import time
    text = "the shop sells the parts " * 480
    started = time.monotonic()
    assert not rules.quoted("the shop ... " * 20 + "missing words", text)
    assert rules.quoted("the shop ... " * 20 + "sells the parts", text)
    assert not rules.quoted("the shop ... " * 70 + "missing words", text)
    assert not rules.quoted("the shop ... " * 200, text)  # too long to be a few words
    assert time.monotonic() - started < 1


def test_an_answer_is_read_from_fences_and_words_around_it():
    found = rules.read_answer("Here:\n```json\n" + answer(values(7)) + "\n```", TEXT)
    assert found["monetization"] == {"value": 7, "reason": "About monetization.", "quote": QUOTE}


@pytest.mark.parametrize("quote, found", [
    ("“A reminder… after THREE days”", True),
    ("track machine shop quotes ... sees which customers", True),
    ("reminder after five days", False),
    ("quote", False),  # one word is no quote
    ("shop ... the", False),  # nor are two apart: they are in nearly any text
    ("which customers never answer ... track machine shop", False),  # not in this order
    ("ne quote ge", False),  # parts of words
    ("", False),
])
def test_a_quote_must_be_in_the_text(quote, found):
    assert rules.quoted(quote, TEXT) is found


@pytest.mark.parametrize("given", [0, 11, 7.5, "7", True, [7], 10 ** 30, float("nan")])
def test_a_value_out_of_its_limits_is_not_known(given):
    text = answer(values(7)).replace('"monetization": {"value": 7', f'"monetization": {{"value": {json.dumps(given)}')
    found = rules.read_answer(text, TEXT)
    assert found["monetization"]["value"] is None and found["distribution"]["value"] == 7


def test_a_value_without_a_reason_or_a_real_quote_is_not_known():
    data = json.loads(answer(values(7)))["factors"]
    data["monetization"]["quote"] = "customers pay forty dollars a month"
    data["distribution"]["reason"] = " "
    data["complexity"].pop("quote")
    found = rules.read_answer(json.dumps(data), TEXT)
    assert [found[name]["value"] for name in ("monetization", "distribution", "complexity")] == [None] * 3
    assert "didn't rest on words that are in the idea" in found["monetization"]["reason"]


def test_only_reuse_and_strategic_fit_may_rest_on_the_projects():
    around = "Gear Game Daily (GGD, live): a site with daily gear reviews"
    data = json.loads(answer(values(7)))["factors"]
    for name in ("code_reuse", "strategic_fit", "personal_fit"):
        data[name]["quote"] = "daily gear reviews"
    found = rules.read_answer(json.dumps(data), TEXT, around)
    assert [found[n]["value"] for n in ("code_reuse", "strategic_fit", "personal_fit")] == [7, 7, None]


@pytest.mark.parametrize("text", [
    "", "I can't score this.", "[1, 2]", '{"factors": 3}', '{"factors": {"monetization"', "{" * 5000 + "}",
    json.dumps({"factors": {"monetization": {"value": 7}}}),
    # Every value rests on words that aren't there: that says nothing about the idea
    answer(values(7), quote="nothing like this is in it"),
])
def test_an_answer_that_cannot_be_used_is_refused(text):
    with pytest.raises(rules.BadAnswer):
        rules.read_answer(text, TEXT)


def test_factors_of_another_shape_are_no_word_about_the_idea():
    bare = {f.id: 7 for f in rules.FACTORS}
    renamed = {f.id: {"score": 7, "reason": "r", "quote": QUOTE} for f in rules.FACTORS}
    for data in (bare, renamed):
        with pytest.raises(rules.BadAnswer):
            rules.read_answer(json.dumps({"factors": data}), TEXT)
    mixed = {**json.loads(answer(values(7)))["factors"], "complexity": 7, "maintenance": None}
    found = rules.read_answer(json.dumps(mixed), TEXT)
    assert found["complexity"]["reason"] == "The model's answer about it couldn't be read"
    assert (found["maintenance"]["reason"], found["distribution"]["value"]) == (rules.NOT_SAID, 7)


def test_a_model_that_finds_nothing_said_is_believed():
    found = rules.read_answer(answer(values(None)), TEXT)
    assert {one["value"] for one in found.values()} == {None}
    assert found["monetization"]["reason"] == rules.NOT_SAID


def test_long_reasons_and_unstorable_characters_are_cut():
    data = json.loads(answer(values(7)))["factors"]
    data["monetization"]["reason"] = "a\x00b\ud800 " + "long " * 200
    reason = rules.read_answer(json.dumps(data), TEXT)["monetization"]["reason"]
    assert reason.startswith("ab long") and len(reason) <= rules.MAX_REASON and reason.endswith("…")


# ── The job ───────────────────────────────────────────────────────

async def test_a_new_idea_is_scored_kept_and_listed_for_the_brief(client, idea, db):
    before = await score_of(client, idea)
    assert (before["state"], before["waiting"], before["total"]) == ("none", True, None)
    model = FakeModel(answer(values(7, monetization=4)))
    await run(model)
    (call,) = model.calls
    assert call[1:] == ("idea.score", True) and TEXT in call[0]
    row = await db.fetchrow("select * from ideas")
    # 70 less 4.5
    assert (row["score_total"], row["recommendation"], row["status"]) == (66, "build now", "new")
    assert row["score_explanation"].startswith("66 of 100: build now.")
    kept = json.loads(row["score_breakdown"])
    assert kept["factors"]["monetization"] == {
        "weight": 15, "value": 4, "by": "model", "reason": "About monetization.", "quote": QUOTE}
    after = await score_of(client, idea)
    assert (after["state"], after["waiting"], after["total"]) == ("scored", False, 66)
    assert factor(after, "monetization")["points"] == 6
    # L4: approved at once, done, and in the morning brief's list
    (req,) = (await client.get("/api/approvals?level=L4&status=approved")).json()
    assert (req["type"], req["outcome"]) == ("idea.score", "ok")
    assert "66 of 100 (build now): Quote tracker" in req["title"]
    listed = (await client.get("/api/ideas")).json()[0]
    assert (listed["score_total"], listed["recommendation"]) == (66, "build now")
    # Once is enough
    await run(model)
    assert len(model.calls) == 1


async def test_a_thin_idea_never_reaches_the_model(client, db):
    idea = (await client.post("/api/ideas", json={"title": "App", "raw_description": "An app for X"})).json()
    model = FakeModel(answer(values(9)))
    await run(model)
    assert model.calls == []
    score = await score_of(client, idea)
    assert (score["state"], score["total"], score["waiting"]) == ("too-little", None, False)
    assert score["explanation"].startswith("Too little to go on for a score")
    assert score["next_step"].startswith("Find out first: ")
    # No score was given, so nothing is filed as done
    assert (await client.get("/api/approvals")).json() == []


async def test_new_words_or_answers_bring_a_new_score(client, idea, db):
    model = FakeModel(answer(values(5)), answer(values(8)), answer(values(9)))
    await run(model)
    await db.execute("update ideas set raw_description = raw_description || ' Shops pay monthly.'")
    assert (await score_of(client, idea))["waiting"] is True
    await run(model)
    assert (await score_of(client, idea))["total"] == 80
    await db.execute("update ideas set clarification_state = $1", intake(
        earning={"value": "Shops with ten people pay", "source": "said"},
        reach={"value": "Ads on the radio", "source": "guess"},
        problem={"value": "Track machine shop quotes", "source": "said", "quoted": "idea"},
        audience="junk"))
    await run(model)
    said = model.calls[-1][0]
    assert "Earning: Shops with ten people pay" in said
    assert "Ads on the radio" not in said and "Problem:" not in said
    assert (await score_of(client, idea))["total"] == 90


async def test_a_short_answer_counts_whatever_the_ideas_text_holds(client, idea, db):
    """"no" is in "know", and "free" in "freezer": Hunter said something new all the same."""
    await db.execute("update ideas set raw_description = raw_description || ' Shops know their freezer.'")
    model = FakeModel(answer(values(7)))
    await run(model)
    await db.execute("update ideas set clarification_state = $1", intake(
        earning={"value": "no", "source": "said"}, constraints={"value": "free", "source": "said"}))
    assert (await score_of(client, idea))["waiting"] is True
    await run(model)
    assert "Earning: no" in model.calls[1][0] and "Constraints: free" in model.calls[1][0]


async def test_a_score_waits_for_austins_questions(client, idea, db):
    await db.execute("update ideas set clarification_state = $1, updated_at = now()", intake("asking"))
    model = FakeModel(answer(values(7)))
    await run(model)
    score = await score_of(client, idea)
    assert model.calls == [] and score["waiting"] and score["questions_open"]
    # Hunter wants it now
    res = await client.post(f"/api/ideas/{idea['id']}/score")
    assert res.json()["asked"] is True
    await run(model)
    assert (await score_of(client, idea))["total"] == 70
    # Questions nobody answers don't hold it up for ever
    await db.execute("update ideas set score_breakdown = null, score_total = null, "
                     "updated_at = now() - interval '61 minutes'")
    await run(model)
    assert (await score_of(client, idea))["total"] == 70


async def test_the_model_gets_the_projects_but_not_the_parked_ones(client, idea, apx, db):
    await client.post("/api/projects", json={"name": "Old thing", "type": "saas", "key": "OLD"})
    await db.execute("update projects set stage = 'parked' where key = 'OLD'")
    await db.execute("insert into reusable_assets (id, name, type, description) "
                     "values ($1, 'Sign-in', 'pattern', 'Email links')", uuid.uuid4())
    model = FakeModel(answer(values(7)))
    await run(model)
    assert "APX" in model.calls[0][0] and "Old thing" not in model.calls[0][0]
    assert "Sign-in: Email links" in model.calls[0][0]


async def test_an_idea_without_a_usable_answer_is_tried_again_then_left(client, idea, db):
    model = FakeModel("no JSON here")
    await run(model)
    score = await score_of(client, idea)
    assert (score["state"], score["waiting"]) == ("none", True)
    assert score["problem"] == "the answer wasn't the JSON that was asked for"
    for _ in range(idea_score.MAX_TRIES + 2):
        await run(model)
    assert len(model.calls) == idea_score.MAX_TRIES
    assert (await score_of(client, idea))["waiting"] is False
    # The idea isn't blamed for it
    score = await score_of(client, idea)
    assert (score["state"], score["explanation"]) == ("none", None)
    assert {f["reason"] for f in score["factors"]} == {rules.NOT_READ}
    assert await db.fetchval("select score_explanation from ideas") is None
    # New words get all their tries, not only the last one
    await db.execute("update ideas set raw_description = raw_description || ' Shops pay monthly.'")
    for _ in range(idea_score.MAX_TRIES + 2):
        await run(model)
    assert len(model.calls) == 2 * idea_score.MAX_TRIES
    # Hunter's word starts it again
    res = await client.post(f"/api/ideas/{idea['id']}/score")
    assert res.status_code == 200 and res.json()["waiting"] is True and res.json()["problem"] is None
    await run(FakeModel(answer(values(7))))
    assert (await score_of(client, idea))["total"] == 70


async def test_one_broken_idea_does_not_keep_the_others_waiting(client, idea, db, monkeypatch):
    await client.post("/api/ideas", json={"title": "Another", "raw_description": TEXT})
    real = idea_score.score_one

    async def breaks(idea_id, *args):
        if str(idea_id) == idea["id"]:
            raise RuntimeError("broken")
        return await real(idea_id, *args)
    monkeypatch.setattr(idea_score, "score_one", breaks)
    await run(FakeModel(answer(values(7))))
    assert await db.fetchval("select title from ideas where score_total = 70") == "Another"


async def test_a_long_list_of_parts_says_that_it_is_cut(client, idea, db):
    await db.executemany("insert into reusable_assets (id, name, type, description) values ($1, $2, 'x', 'd')",
                         [(uuid.uuid4(), f"Part {n:02}") for n in range(43)])
    model = FakeModel(answer(values(7)))
    await run(model)
    assert "Parts they can share (and 3 more that aren't listed):\nPart 00: d" in model.calls[0][0]


async def test_an_outage_is_waited_out(client, idea, db):
    """A model that gives no answer says nothing about the idea: the round stops, and after some
    misses it is tried once an hour, so an evening without the model costs no idea its score."""
    from src.llm import ProviderError
    await client.post("/api/ideas", json={"title": "Another", "raw_description": TEXT})
    down = FakeModel(fail=ProviderError("LiteLLM could not be reached"))
    await run(down)
    assert len(down.calls) == 1
    for _ in range(20):
        await run(down)
    assert len(down.calls) == 2 * idea_score.MAX_TRIES
    assert (await score_of(client, idea))["waiting"] is True
    later = "update ideas set score_breakdown = jsonb_set(score_breakdown, '{missed_at}', '\"2026-01-01T00:00:00+00:00\"')"
    await db.execute(later)
    await run(FakeModel(answer(values(7))))
    assert await db.fetchval("select count(*) from ideas where score_total = 70") == 2


async def test_an_idea_without_an_answer_for_a_day_is_told_and_tried_daily(client, idea, db, told):
    from src.llm import ProviderError
    down = FakeModel(fail=ProviderError("LiteLLM could not be reached"))

    async def hours_pass(n: int) -> None:
        await db.execute(f"""update ideas set score_breakdown = jsonb_set(score_breakdown, '{{missed_at}}',
            to_jsonb((now() - interval '{n} hours')::text)) where score_breakdown->>'missed_at' is not null""")
    for _ in range(idea_score.MANY_MISSES):
        assert told == []
        await run(down)
        await hours_pass(2)
    ref = idea["id"][:6]
    assert told == [f"No score for 1 idea:\n{ref} Quote tracker: LiteLLM could not be reached "
                    "(tried again once a day)\nScore again on the Ideas page tries at once."]
    # Two hours are not enough any more; it still waits, and is told once
    await run(down)
    assert len(down.calls) == idea_score.MANY_MISSES
    assert (await score_of(client, idea))["waiting"] is True
    # Another one the same day waits for the next day's message
    other = (await client.post("/api/ideas", json={"title": "Another", "raw_description": TEXT})).json()
    for _ in range(idea_score.MAX_TRIES):
        await run(FakeModel("no JSON here"))
    assert (await score_of(client, other))["waiting"] is False and len(told) == 1
    await db.execute("""update ideas set score_breakdown = jsonb_set(score_breakdown, '{told_at}',
        '"2026-01-01T00:00:00+00:00"') where title = 'Quote tracker'""")
    await run(down)
    assert len(told) == 2 and "Another: the answer wasn't the JSON" in told[1]
    assert "(not tried again by itself)" in told[1] and "Quote tracker" not in told[1]
    # A day later the model is back
    await hours_pass(25)
    await run(FakeModel(answer(values(7))))
    assert (await score_of(client, idea))["total"] == 70


async def test_many_ideas_without_a_score_make_one_message(client, db, told):
    for n in range(7):
        await client.post("/api/ideas", json={"title": f"Idea number {n}", "raw_description": TEXT})
    await db.execute("update ideas set score_breakdown = '{}'")
    async with sessions()() as session:
        for i in await idea_score._ideas(session):
            idea_score.keep(i, misses=idea_score.MANY_MISSES, tried=idea_score.material(i).basis,
                            missed_at="2099-01-01T00:00:00+00:00", problem="local timed out")
        await session.commit()
    await run(FakeModel("never asked"))
    (text,) = told
    assert text.startswith("No score for 7 ideas:") and "… and 2 more" in text
    await run(FakeModel("never asked"))
    assert len(told) == 1


async def test_a_message_that_was_not_sent_is_tried_again(client, idea, told, monkeypatch):
    async def fails(text):
        return False
    with monkeypatch.context() as m:
        m.setattr(approvals, "tell_owner", fails)
        for _ in range(idea_score.MAX_TRIES):
            await run(FakeModel("no JSON here"))
    await run(FakeModel("never asked"))
    await run(FakeModel("never asked"))
    assert len(told) == 1


async def test_a_changed_idea_that_is_stuck_again_is_told_again(client, idea, db, told):
    async def gives_up() -> None:
        for _ in range(idea_score.MAX_TRIES):
            await run(FakeModel("no JSON here"))
    await gives_up()
    assert len(told) == 1
    await db.execute("update ideas set raw_description = raw_description || ' It also sends reminders.'")
    await gives_up()
    assert len(told) == 1  # once a day at most
    await db.execute("""update ideas set score_breakdown = jsonb_set(score_breakdown, '{told_at}',
        '"2026-01-01T00:00:00+00:00"')""")
    await run(FakeModel("never asked"))
    await run(FakeModel("never asked"))
    assert len(told) == 2


async def test_a_score_in_between_does_not_bring_a_second_message_the_same_day(client, idea, db, told):
    for _ in range(idea_score.MAX_TRIES):
        await run(FakeModel("no JSON here"))
    assert len(told) == 1
    await client.post(f"/api/ideas/{idea['id']}/score")
    await run(FakeModel(answer(values(7))))
    assert (await score_of(client, idea))["total"] == 70
    await client.post("/api/ideas", json={"title": "Another", "raw_description": TEXT})
    for _ in range(idea_score.MAX_TRIES):
        await run(FakeModel("no JSON here"))
    assert len(told) == 1
    # Nor does deleting the one it was about
    await db.execute("update ideas set deleted_at = now() where title = 'Quote tracker'")
    await run(FakeModel("never asked"))
    assert len(told) == 1


async def test_a_correction_made_at_once_is_not_replaced(client, idea, db, monkeypatch):
    create = approvals.create

    async def corrected_at_once(*args, **kwargs):
        req = await create(*args, **kwargs)
        await db.execute("update approval_requests set outcome = 'corrected' where id = $1", req.id)
        return req
    monkeypatch.setattr(approvals, "create", corrected_at_once)
    await run(FakeModel(answer(values(7))))
    assert await db.fetchval("select outcome from approval_requests where type = 'idea.score'") == "corrected"
    assert (await score_of(client, idea))["total"] == 70


async def test_a_cut_list_of_projects_says_so(client, db, monkeypatch):
    monkeypatch.setattr(idea_score, "AROUND_CHARS", 20)
    await client.post("/api/projects", json={"name": "A project with a long name", "key": "LNG", "type": "saas",
                                             "stage": "live"})
    async with sessions()() as session:
        assert (await idea_score.around(session)).endswith("\n(the list goes on)")


async def test_scoring_does_not_count_as_a_change_of_the_idea(client, idea, db):
    before = await db.fetchval("select updated_at from ideas")
    await client.put(f"/api/ideas/{idea['id']}/score/complexity", json={"value": 7})
    await run(FakeModel("no JSON here"))
    await run(FakeModel(answer(values(7))))
    assert await db.fetchval("select updated_at from ideas") == before


async def test_answers_count_beside_a_very_long_idea(client, idea, db):
    long = " ".join(f"word{n}" for n in range(3000))
    await db.execute("update ideas set raw_description = $1", long)
    model = FakeModel(answer(values(7), quote="word1 word2"))
    await run(model)
    await db.execute("update ideas set clarification_state = $1", intake(
        earning={"value": "Shops with ten people pay", "source": "said"}))
    await run(model)
    assert len(model.calls) == 2 and "Earning: Shops with ten people pay" in model.calls[1][0]
    # A change past what the model gets is a change too
    await db.execute("update ideas set raw_description = raw_description || ' more'")
    assert (await score_of(client, idea))["waiting"] is True


async def test_a_bad_answer_keeps_the_score_it_had(client, idea, db):
    await run(FakeModel(answer(values(7))))
    await client.post(f"/api/ideas/{idea['id']}/score")
    await run(FakeModel("no JSON here"))
    score = await score_of(client, idea)
    assert (score["total"], score["waiting"]) == (70, True) and "wasn't the JSON" in score["problem"]


@pytest.mark.parametrize("error", ["GpuHeldError", "GpuBusyError"])
async def test_a_gpu_without_a_turn_is_no_try(client, idea, db, error):
    from src import llm
    await client.post("/api/ideas", json={"title": "Another", "raw_description": TEXT})
    model = FakeModel(fail=getattr(llm, error)("held"))
    await run(model)
    assert len(model.calls) == 1  # and the round stops
    assert await db.fetchval("select count(*) from ideas where score_breakdown is not null "
                             "and score_breakdown != 'null'") == 0


async def test_nothing_is_scored_while_paused(client, idea, told):
    await client.post("/api/control/pause", json={})
    model = FakeModel(answer(values(7)))
    await run(model)
    assert model.calls == []


async def test_a_pause_while_the_model_works_keeps_nothing(client, idea, told, db):
    class PausesIt(FakeModel):
        async def complete(self, *args, **kwargs):
            await db.execute("insert into control_state (id, paused) values (1, true) "
                             "on conflict (id) do update set paused = true")
            return await super().complete(*args, **kwargs)
    await run(PausesIt(answer(values(7))))
    assert (await score_of(client, idea))["state"] == "none"


async def test_an_idea_changed_while_the_model_works_is_read_again(client, idea, db):
    class ChangesIt(FakeModel):
        async def complete(self, *args, **kwargs):
            await db.execute("update ideas set title = 'Something else'")
            return await super().complete(*args, **kwargs)
    await run(ChangesIt(answer(values(7))))
    assert (await score_of(client, idea))["total"] is None
    await run(FakeModel(answer(values(6))))
    assert (await score_of(client, idea))["total"] == 60


async def test_questions_that_open_while_the_model_works_are_waited_for(client, idea, db):
    class AustinAsks(FakeModel):
        async def complete(self, *args, **kwargs):
            await db.execute("update ideas set clarification_state = $1, updated_at = now()",
                             intake("asking"))
            return await super().complete(*args, **kwargs)
    await run(AustinAsks(answer(values(7))))
    score = await score_of(client, idea)
    assert (score["state"], score["waiting"], score["questions_open"]) == ("none", True, True)


async def test_decided_and_deleted_ideas_are_left_alone(client, idea, db):
    await db.execute("update ideas set status = 'killed'")
    model = FakeModel(answer(values(7)))
    await run(model)
    path = f"/api/ideas/{idea['id']}/score"
    for res in (await client.post(path), await client.put(f"{path}/monetization", json={"value": 9}),
                await client.delete(f"{path}/monetization")):
        assert (res.status_code, res.json()["detail"]) == (
            409, "The idea is killed: its score stays as it is")
    assert await idea_score._main(idea["id"][:6], True, model) == 1
    assert (await score_of(client, idea))["waiting"] is False
    await db.execute("update ideas set status = 'new', deleted_at = now()")
    await run(model)
    assert model.calls == [] and (await client.get(f"/api/ideas/{idea['id']}/score")).status_code == 404


async def test_below_l4_only_what_hunter_asks_for_is_scored(client, idea, db):
    await db.execute("insert into action_levels (type, level, clean_runs) values ('idea.score', 'L3', 0)")
    model = FakeModel(answer(values(7)))
    await run(model)
    assert model.calls == []
    before = await score_of(client, idea)
    assert (before["waiting"], before["asked"]) == (False, False)
    res = await client.post(f"/api/ideas/{idea['id']}/score")
    assert (res.json()["waiting"], res.json()["asked"]) == (True, True)
    await run(model)
    assert (await score_of(client, idea))["total"] == 70
    # He asked: that isn't something APEX did by itself
    assert (await client.get("/api/approvals")).json() == []


async def test_a_round_takes_a_few_ideas_the_asked_one_first_then_the_oldest(client, idea, db):
    for n in range(4):
        res = await client.post("/api/ideas", json={"title": f"Idea number {n}", "raw_description": TEXT})
    await client.post(f"/api/ideas/{res.json()['id']}/score")  # the newest
    model = FakeModel(answer(values(7)))
    await run(model)
    assert [call[0].split("\n")[0] for call in model.calls] == [
        "The idea: Idea number 3", f"The idea: {TITLE}", "The idea: Idea number 0"]
    await run(model)
    assert await db.fetchval("select count(*) from ideas where score_total = 70") == 5


async def test_new_rules_work_the_score_out_again_without_the_model(client, idea, db):
    model = FakeModel(answer(values(7)))
    await run(model)
    await db.execute("update ideas set score_total = 1, "
                     "score_breakdown = jsonb_set(score_breakdown, '{rules}', '0')")
    await run(model)
    assert await db.fetchval("select score_total from ideas") == 70 and len(model.calls) == 1


async def test_an_idea_decided_meanwhile_keeps_its_score_when_the_rules_change(client, idea, db,
                                                                              monkeypatch):
    await run(FakeModel(answer(values(7))))
    await db.execute("update ideas set score_total = 1, "
                     "score_breakdown = jsonb_set(score_breakdown, '{rules}', '0')")
    lock = idea_score.locked

    async def decided_first(session, idea_id):
        await db.execute("update ideas set status = 'promoted'")
        return await lock(session, idea_id)
    monkeypatch.setattr(idea_score, "locked", decided_first)
    await run(FakeModel(answer(values(7))))
    assert await db.fetchval("select score_total from ideas") == 1


# ── Hunter's own values ───────────────────────────────────────────

async def test_hunters_value_stays_when_the_idea_is_scored_again(client, idea, db):
    await run(FakeModel(answer(values(7))))
    path = f"/api/ideas/{idea['id']}/score"
    res = await client.put(f"{path}/monetization", json={"value": 1, "reason": "Nobody pays for this"})
    assert res.status_code == 200, res.text
    mine = factor(res.json(), "monetization")
    assert (mine["value"], mine["by"], mine["suggested"]) == (1, "hunter", 7)
    assert (res.json()["total"], res.json()["waiting"]) == (61, False)
    assert await db.fetchval("select score_total from ideas") == 61
    await client.post(path)
    await run(FakeModel(answer(values(8))))
    score = await score_of(client, idea)
    assert score["total"] == 70  # 80 less 10.5, rounded
    assert factor(score, "monetization")["value"] == 1 and factor(score, "monetization")["suggested"] == 8
    # Taken away, the newest suggestion counts
    res = await client.delete(f"{path}/monetization")
    assert (res.json()["total"], factor(res.json(), "monetization")["by"]) == (80, "model")


async def test_hunters_value_set_while_the_model_works_is_kept(client, idea):
    class HunterIsFaster(FakeModel):
        async def complete(self, *args, **kwargs):
            res = await client.put(f"/api/ideas/{idea['id']}/score/complexity", json={"value": 2})
            assert res.status_code == 200
            return await super().complete(*args, **kwargs)
    await run(HunterIsFaster(answer(values(7))))
    assert factor(await score_of(client, idea), "complexity")["value"] == 2


async def test_hunter_alone_can_give_an_idea_its_score(client):
    idea = (await client.post("/api/ideas", json={"title": "App", "raw_description": "An app"})).json()
    for f in rules.FACTORS[:9]:
        res = await client.put(f"/api/ideas/{idea['id']}/score/{f.id}", json={"value": 8})
    assert (res.json()["total"], res.json()["recommendation"]) == (80, "build now")
    model = FakeModel(answer(values(1)))
    await run(model)  # thin: the model is still not asked, and his values stay
    assert model.calls == [] and (await score_of(client, idea))["total"] == 80
    # Nor is it filed as something APEX did
    assert (await client.get("/api/approvals")).json() == []


@pytest.mark.parametrize("body", [
    {"value": 0}, {"value": 11}, {"value": "7"}, {"value": 7.5}, {"value": True}, {},
    {"value": 7, "reason": "x" * 301}, {"value": 7, "reason": "a\x00"}, {"value": 7, "weight": 90}])
async def test_own_values_have_the_same_limits(client, idea, body):
    assert (await client.put(f"/api/ideas/{idea['id']}/score/monetization", json=body)).status_code == 422


async def test_only_hunter_changes_a_score(client, anon, idea):
    from tests.conftest import INTERNAL_KEY
    path = f"/api/ideas/{idea['id']}/score"
    key = {"X-Bot-Auth": INTERNAL_KEY}
    assert (await anon.get(path)).status_code == 401
    assert (await anon.get(path, headers=key)).status_code == 200
    for res in (await anon.post(path, headers=key), await anon.delete(f"{path}/monetization", headers=key),
                await anon.put(f"{path}/monetization", json={"value": 9}, headers=key)):
        assert res.status_code == 403 and res.json()["detail"] == "Only Hunter may change an idea's score"


async def test_unknown_ideas_and_factors(client, idea):
    assert (await client.get(f"/api/ideas/{NOWHERE}/score")).status_code == 404
    assert (await client.put(f"/api/ideas/{NOWHERE}/score/monetization", json={"value": 7})).status_code == 404
    assert (await client.put(f"/api/ideas/{idea['id']}/score/charm", json={"value": 7})).status_code == 422


@pytest.mark.parametrize("status", ["spec_ready", "spec_approved"])
async def test_an_idea_with_a_spec_is_not_sent_for_another(client, idea, db, status):
    await run(FakeModel(answer(values(9))))
    await db.execute("update ideas set status = $1", status)
    assert (await score_of(client, idea))["next_step"] == f"Its spec is ready: /build {idea['id'][:6]} shows it."


async def test_a_decided_idea_has_no_next_step(client, idea, db):
    await run(FakeModel(answer(values(7))))
    assert (await score_of(client, idea))["next_step"].startswith("/build ")
    await db.execute("update ideas set status = 'spec_ready'")
    assert "Its spec is ready" in (await score_of(client, idea))["next_step"]
    await db.execute("update ideas set status = 'promoted'")
    score = await score_of(client, idea)
    assert (score["total"], score["next_step"], score["decided"]) == (70, None, True)
    # Rules that changed since say nothing about it either
    await db.execute("update ideas set score_total = 66, score_explanation = 'As it was.', score_breakdown = "
                     "jsonb_set(jsonb_set(score_breakdown, '{rules}', '0'), "
                     "'{factors,monetization,weight}', '30')")
    await run(FakeModel(answer(values(1))))
    score = await score_of(client, idea)
    assert (score["total"], score["explanation"]) == (66, "As it was.")
    assert factor(score, "monetization")["weight"] == 30


# ── Where it shows ────────────────────────────────────────────────

async def test_austins_list_says_the_score_and_the_recommendation(bot, idea):
    await run(FakeModel(answer(values(7))))
    assert f"{idea['id'][:6]} Quote tracker (70/100, build now)" in await send(bot, "/build")


async def test_many_scores_take_one_line_of_the_brief(bot, client, idea, db):
    from datetime import datetime, timezone
    from tests.test_approvals import file
    docs = await file(client, "scribe.doc_fix", title="Fixed the docs table")
    await run(FakeModel(answer(values(7))))
    lines = await bot.brief_automatic_lines(datetime.now(timezone.utc))
    assert "Scored the idea" in lines[1]  # one keeps its own line
    for n in range(12):
        await client.post("/api/ideas", json={"title": f"Idea number {n}", "raw_description": TEXT})
    for _ in range(4):
        await run(FakeModel(answer(values(7))))
    lines = await bot.brief_automatic_lines(datetime.now(timezone.utc))
    assert lines == ["Approved automatically since yesterday (14):",
                     "Scored 13 ideas: see the Ideas page",
                     f"{docs['key']} Fixed the docs table (no result reported yet)"]


def test_the_job_is_scheduled():
    from src.scheduler.jobs import JOBS
    (job,) = [j for j in JOBS if j.id == "idea-scores"]
    assert job.run.__name__ == "idea_scores" and job.module == "oracle"


async def test_the_keyboard_command_leaves_an_idea_decided_meanwhile(client, idea, db, capsys):
    class DecidesIt(FakeModel):
        async def complete(self, *args, **kwargs):
            await db.execute("update ideas set status = 'rejected'")
            return await super().complete(*args, **kwargs)
    assert await idea_score._main(idea["id"][:6], True, DecidesIt(answer(values(7)))) == 1
    assert "nothing was saved" in capsys.readouterr().out
    assert await db.fetchval("select score_total from ideas") is None


async def test_the_keyboard_command(client, idea, db, capsys):
    ref = idea["id"].replace("-", "")[:6]
    model = FakeModel(answer(values(7)))
    assert await idea_score._main(ref, False, model) == 0
    out = capsys.readouterr().out
    assert "70 of 100: build now" in out and out.strip().endswith("Nothing was saved.")
    assert await db.fetchval("select score_total from ideas") is None
    assert await idea_score._main(ref, True, model) == 0
    assert await db.fetchval("select score_total from ideas") == 70
    capsys.readouterr()
    assert await idea_score._main(None, False) == 0
    assert f"{ref} 70 of 100, build now: Quote tracker\n1 idea" in capsys.readouterr().out
    assert await idea_score._main("ffffffffff", False) == 1
    assert await idea_score._main(ref, False, FakeModel("no")) == 1
    assert "No score: the answer wasn't the JSON" in capsys.readouterr().out
