"""Ventures' promotion suggestions (src/ventures/promotion.py): whose turn it is, what the local model
gets, the checks on its words, and the daily job."""
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from src import llm
from src.config import get_settings
from src.ventures import drafts, promotion
from src.ventures.cmo import CMO
from tests.test_approvals import told  # noqa: F401 (fixture)
from tests.test_ventures import page, role_of

GOOD = "I made Gear Tales, a daily page with stories for hunters. Have a look: [link]"
LINKED = GOOD.replace("[link]", "https://tales.example.com")


class Model:
    """Gives its answers in turn, and the last one from then on."""
    def __init__(self, *answers, error=None):
        self.answers, self.error, self.asked = list(answers) or [GOOD], error, []

    async def complete(self, system, user, **options):
        self.asked.append((system, user, options))
        if self.error:
            raise self.error
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        # A subject for an email, none for the rest, as asked
        subject = "A page for your readers" if "One short email" in user else ""
        return answer if answer.startswith("{") else json.dumps({"subject": subject, "text": answer})


async def live(client, db, key="GGD", name="Gear Tales", **changes) -> dict:
    made = (await client.post("/api/projects", json={"name": name, "type": "content-engine", "key": key,
                                                     "stage": "live"})).json()
    values = {"short_description": "A daily page with stories for hunters", "goal": "1000 visitors a day",
              "live_url": "https://tales.example.com", **changes}
    for column, value in values.items():
        await db.execute(f"update projects set {column} = $1 where id = $2", value, uuid.UUID(made["id"]))
    return made


async def drafted(client) -> list[dict]:
    return (await client.get("/api/ventures/drafts")).json()


async def week_later(db):
    await db.execute("update approval_requests set created_at = created_at - interval '7 days'")


def material(way=0, **changes) -> promotion.Material:
    from src.db.models import Project
    project = Project(key="GGD", name="Gear Tales", short_description="A daily page with 3 stories for hunters",
                      live_url="https://tales.example.com", goal="1000 visitors", monthly_revenue_usd=12)
    return promotion.Material(project, promotion.WAYS[way], **changes)


# ── The ways ──────────────────────────────────────────────────────

def test_every_way_is_a_kind_of_the_cmo():
    assert {way.kind for way in promotion.WAYS} == set(CMO.kinds) - {"newsletter"}  # newsletter.py's own
    assert all(way.limit <= drafts.MAX_TEXT for way in promotion.WAYS)


# ── The checks ────────────────────────────────────────────────────

@pytest.mark.parametrize("text, problem", [
    (GOOD, None),
    ("Gear Tales has 3 stories a day. [link]", None),
    ("I made Gear Tales and I’m curious what you’d add. [link]", None),
    ('I made it. "It works." That is it. (Really.) Have a look: [link]', None),
    ("It works with: Etsy. [link]", "not in the material: Etsy"),
    ("Would you look at Gear Tales? I'd like to know what's missing.\nThanks! [link]", None),
    (GOOD.replace(" [link]", ""), "exactly once"),
    (GOOD + " [link]", "exactly once"),
    (GOOD + " Hi [Name]", "nothing to fill in"),
    (GOOD + " Or see https://other.example.com", "no address"),
    (GOOD + " Or see geartales.com", "no address yourself: geartales.com"),
    (GOOD + " Or see gear-tales.co.uk.", "no address yourself: gear-tales.co.uk"),
    (GOOD + " Or see geartales.io/daily", "no address yourself: geartales.io/daily"),
    (GOOD + " Write to hello@geartales.com!", "no address yourself: hello@geartales.com"),
    (GOOD + " Follow @geartales", "no address yourself: @geartales"),
    (GOOD + " It is for stories, e.g. of hunters... and more.", None),
    (GOOD + " " + "x" * 400, "too long"),
    ("x" * (400 - len(" [link]") - 2) + " [link]", "too long"),  # with the address in its place
    ("The best page for hunters: [link]", "doesn't say this: best"),
    ("It is free for hunters. [link]", "doesn't say this: free"),
    ("Hunters love it, and people say so. [link]", "doesn't say this: people say"),
    ("It has 12 stories for hunters. [link]", "not in the material: 12"),
    ("It has five stories for hunters. [link]", "not in the material: five"),
    ("It has twenty stories for hunters. [link]", "not in the material: twenty"),
    ("It has forty-five stories for hunters. [link]", "not in the material: forty"),
    ("It has fifteen stories for hunters. [link]", "not in the material: fifteen"),
    ("A page for hunters in Texas. [link]", "not in the material: Texas"),
    ("GGD has stories for hunters. [link]", "not in the material: GGD"),
])
def test_what_the_words_may_say(text, problem):
    wrong = promotion.problems_in(promotion.Words(text=text), material())
    assert (wrong == []) if problem is None else any(problem in one for one in wrong), wrong


def test_no_other_address_of_the_material_goes_along():
    found = material()
    found.project.short_description += ". Was at old.example.com, ask me@example.com or @geartales. Made with Node.js"
    for text, fine in (("Gear Tales was at old.example.com: [link]", False), ("Ask me@example.com. [link]", False),
                       ("Follow @geartales. [link]", False), ("I made it with Node.js. [link]", True),
                       ("It is at tales.example.com: [link]", True)):
        wrong = promotion.problems_in(promotion.Words(text=text), found)
        assert any("no address yourself" in one for one in wrong) is not fine, (text, wrong)
    found.project.name = "Tales.com"
    assert promotion.problems_in(promotion.Words(text="I made Tales.com. [link]"), found) == []


def test_an_email_needs_a_subject_that_says_no_more_than_the_text_may():
    email = next(n for n, way in enumerate(promotion.WAYS) if way.subject)
    assert promotion.problems_in(promotion.Words(text=GOOD), material(email)) == ["the email has no subject"]
    wrong = promotion.problems_in(promotion.Words(subject="The best page", text=GOOD), material(email))
    assert wrong == ["the material doesn't say this: best"]


def test_the_model_never_gets_what_a_stranger_must_not_read(monkeypatch):
    # Without the marks around the material, whose random letters may hold a 12
    monkeypatch.setattr(promotion, "fenced", lambda text, name: text)
    asked = material(notes=["Too loud"]).question()
    assert "Gear Tales" in asked and "Too loud" in asked
    for private in ("1000", "12", "GGD", "tales.example.com"):
        assert private not in asked


@pytest.mark.parametrize("answer", ["", "no json", "[]", '{"text": ""}', '{"subject": "x"}', '{"text": 3}'])
def test_an_answer_that_is_no_draft_is_none(answer):
    assert promotion.read(answer) is None


def test_what_cannot_be_stored_is_taken_out():
    words = promotion.read('{"subject": " a \\n b ", "text": "one\\u0000\\r\\ntwo\\ud800 "}')
    assert (words.subject, words.text) == ("a b", "one\ntwo")


# ── A look ────────────────────────────────────────────────────────

async def test_a_live_project_gets_one_draft_a_week(client, db, told):
    await live(client, db)
    await live(client, db, key="NEW", name="Not live", stage="planning")
    model = Model()
    result = await promotion.look(model)
    (draft,) = await drafted(client)
    assert result.made == {"GGD": draft["key"]} and result.none == {}
    assert (draft["kind"], draft["text"], draft["state"]) == ("post", LINKED, "waiting")
    assert draft["sources"][0]["label"] == "GGD's own description"
    _, _, options = model.asked[0]
    assert options["sensitive"] is True and options["task_type"] == promotion.TASK
    # While it waits there is no second one, also by hand
    await week_later(db)
    for asked in (False, True):
        result = await promotion.look(model, asked=asked)
        assert result.none == {"GGD": f"{draft['key']} still waits for you"} and len(model.asked) == 1
    await client.post(f"/api/approvals/{draft['key']}/approve")
    await promotion.look(model)
    assert [d["kind"] for d in await drafted(client)] == ["community", "post"]


async def test_the_ways_take_turns_and_a_reason_is_passed_on(client, db):
    await live(client, db)
    model, kinds = Model(), []
    for n in range(5):
        await promotion.look(model)
        (draft,) = [d for d in await drafted(client) if d["state"] == "waiting"]
        kinds.append(draft["kind"])
        await client.post(f"/api/approvals/{draft['key']}/reject", json={"note": f"Reason {n}"})
        assert (await promotion.look(model)).none == {"GGD": "it had one in the last 7 days"}
        await week_later(db)
    assert kinds == ["post", "community", "email", "listing", "post"]
    assert "Reason 3\n- Reason 2\n- Reason 1" in model.asked[-1][1] and "Reason 0" not in model.asked[-1][1]
    email = next(d for d in await drafted(client) if d["kind"] == "email")
    assert email["subject"] == "A page for your readers"


async def test_a_week_is_counted_in_whole_days(client, db):
    from src.db.models import Project
    from src.db.session import AsyncSessionLocal
    made = await live(client, db)
    await promotion.look(Model())
    await client.post(f"/api/approvals/{(await drafted(client))[0]['key']}/reject")
    # Filed some minutes after the look of that morning began
    await db.execute("update approval_requests set created_at = '2027-01-04 15:20+00'")
    async with AsyncSessionLocal() as session:
        project = await session.get(Project, uuid.UUID(made["id"]))
        found = [await promotion.gather(session, project, datetime(2027, 1, day, 15, 0, tzinfo=timezone.utc))
                 for day in (10, 11)]
    assert found[0] == "it had one in the last 7 days" and isinstance(found[1], promotion.Material)


async def test_asked_for_by_hand_it_need_not_wait_a_week(client, db):
    await live(client, db)
    await promotion.look(Model())
    await client.post(f"/api/approvals/{(await drafted(client))[0]['key']}/reject")
    assert (await promotion.look(Model(), "GGD", asked=True)).made


async def test_only_so_many_wait_at_once(client, db):
    for n in range(promotion.MAX_WAITING + 1):
        await live(client, db, key="GG" + "ABCDEF"[n])
    result = await promotion.look(Model())
    assert len(result.made) == promotion.MAX_WAITING
    assert result.none == {"GG" + "ABCDEF"[promotion.MAX_WAITING]: "4 suggestions wait for you"}


@pytest.mark.parametrize("changes, reason", [
    ({"live_url": "https://tales.example.com/?token=" + "a1B2" * 6}, "no live address"),
    ({"live_url": None}, "no live address"), ({"live_url": "javascript:alert(1)"}, "no live address"),
    ({"short_description": "  "}, "description is empty")])
async def test_a_project_that_says_too_little_gets_none(client, db, changes, reason):
    await live(client, db, **changes)
    model = Model()
    assert reason in (await promotion.look(model)).none["GGD"] and model.asked == []


async def test_words_that_fail_are_asked_for_once_more_and_then_left(client, db):
    await live(client, db)
    model = Model("The best page: [link]", GOOD)
    assert (await promotion.look(model)).made
    assert "the material doesn't say this: best" in model.asked[1][1]
    await client.post(f"/api/approvals/{(await drafted(client))[0]['key']}/reject")
    await week_later(db)
    model = Model("The best page: [link]")
    result = await promotion.look(model)
    assert result.made == {} and "passed the checks" in result.none["GGD"] and len(model.asked) == 2
    assert [d["state"] for d in await drafted(client)] == ["rejected"]


async def test_a_held_gpu_ends_the_look(client, db):
    await live(client, db)
    await live(client, db, key="DCL", name="Cut List")
    model = Model(error=llm.GpuHeldError("the GPU is held"))
    result = await promotion.look(model)
    assert (result.stopped, len(model.asked), result.none) == ("the GPU is held", 1, {})


async def test_with_many_projects_each_gets_its_turn(client, db):
    keys = ["GG" + letter for letter in "ABCDEF"]
    for key in keys:
        await live(client, db, key=key)
    await live(client, db, key="AAA", live_url="https://tales.example.com/?token=" + "a1B2" * 6)  # stops nobody
    made = []
    for _ in range(3):
        made.append(list((await promotion.look(Model())).made))
        for draft in await drafted(client):
            if draft["state"] == "waiting":
                await client.post(f"/api/approvals/{draft['key']}/reject")
        await week_later(db)
    assert made == [keys[:4], [*keys[4:], *keys[:2]], keys[2:]]


async def test_an_answer_that_is_cut_off_costs_the_others_nothing(client, db):
    for key in ("AAA", "BBB", "CCC", "DDD"):
        await live(client, db, key=key)

    class Cut(Model):
        async def complete(self, *args, **options):
            self.asked.append(None)
            if len(self.asked) != 2:
                raise llm.ProviderError("the answer was cut off")
            return await Model().complete(*args, **options)
    model = Cut()
    result = await promotion.look(model)
    assert list(result.made) == ["BBB"] and list(result.none) == ["AAA", "CCC", "DDD"]
    assert "cut off" in result.none["AAA"] and result.stopped == "the local model gives no answers"


async def test_a_deleted_projects_draft_takes_no_place(client, db):
    for n in range(promotion.MAX_WAITING):
        await live(client, db, key="GG" + "ABCDEF"[n])
    await promotion.look(Model())
    await live(client, db, key="NEW")
    assert "NEW" in (await promotion.look(Model())).none
    await db.execute("update projects set deleted_at = now() where key = 'GGA'")
    assert "NEW" in (await promotion.look(Model())).made


async def test_a_look_that_files_nothing_shows_it(client, db):
    await live(client, db)
    shown = []
    await promotion.look(Model(), save=False, show=lambda name, draft: shown.append((name, draft.text)))
    assert shown == [("GGD", LINKED)] and await drafted(client) == []


async def test_a_project_parked_while_the_model_wrote_gets_none(client, db):
    await live(client, db)

    class Slow(Model):
        async def complete(self, *args, **options):
            await db.execute("update projects set stage = 'parked'")
            return await super().complete(*args, **options)
    assert (await promotion.look(Slow())).none == {"GGD": "it isn't live any more"}


async def test_a_pause_while_the_model_wrote_stops_the_job_but_not_a_hand_run(client, db):
    await live(client, db)

    class Pausing(Model):
        async def complete(self, *args, **options):
            await client.post("/api/control/pause")
            return await super().complete(*args, **options)
    result = await promotion.look(Pausing())
    assert (result.stopped, result.made) == ("APEX was paused", {}) and await drafted(client) == []
    assert (await promotion.look(Pausing(), "GGD", asked=True)).made


async def test_two_looks_at_once_file_one(client, db):
    await live(client, db)

    class Twice(Model):
        async def complete(self, *args, **options):
            if not self.asked:
                self.asked.append(None)
                await promotion.look(Model())  # the job, while this one is run by hand
            return await super().complete(*args, **options)
    result = await promotion.look(Twice())
    assert "still waits" in result.none["GGD"] and len(await drafted(client)) == 1


async def test_a_draft_decided_on_while_the_model_wrote_still_counts(client, db):
    await live(client, db)

    class Decided(Model):
        async def complete(self, *args, **options):
            if not self.asked:
                self.asked.append(None)
                (key,) = (await promotion.look(Model())).made.values()
                await client.post(f"/api/approvals/{key}/reject")
            return await super().complete(*args, **options)
    result = await promotion.look(Decided())
    (draft,) = await drafted(client)
    assert result.none == {"GGD": f"{draft['key']} was drafted meanwhile"}


async def test_a_draft_that_waits_counts_however_many_came_after_it(client, db):
    await live(client, db)
    await promotion.look(Model())
    (first,) = await drafted(client)
    # As many newer ones, all decided on, as the history goes back
    await db.execute(
        "insert into approval_requests (id, type, level, title, description, proposed_action, requested_by, status, project_id)"
        " select gen_random_uuid(), type, level, title, description, proposed_action, requested_by, 'rejected', project_id"
        " from approval_requests, generate_series(1, 205)")
    assert (await promotion.look(Model(), asked=True)).none == {"GGD": f"{first['key']} still waits for you"}


async def test_what_changed_and_what_scout_found_go_along(client, db):
    from src.events import emit
    from src.scribe import diff_summary
    made = await live(client, db)
    now = datetime.now(timezone.utc)
    summary = diff_summary.ChangeSummary(
        commit="a" * 40, number=12, title="t", merged_at=now - timedelta(days=2), files=1, files_read=1, added=1,
        deleted=0, headline="Readers can save a story", points=[], model="m")
    await emit(diff_summary.KIND, diff_summary.SOURCE, project_id=uuid.UUID(made["id"]),
               payload=summary.model_dump(mode="json"))
    for question, sensitive in (("How could it grow?", True), ("Who is the audience of Gear Tales?", False),
                                *[("Which database?", False)] * 25):  # however many others came after it
        await db.execute(
            "insert into scout_reports (id, question, project_id, sensitive, provider_used, model, answer, requested_by)"
            " values ($1, $2, $3, $4, 'local', 'm', $5, 'x')", uuid.uuid4(), question, uuid.UUID(made["id"]),
            sensitive, f"Answer to {question} says Bowhunters Weekly")
    model = Model("Bowhunters Weekly reads it: [link]", "Readers can save a story now. [link]")
    await promotion.look(model)
    asked = model.asked[0][1]
    assert "- Readers can save a story" in asked and "Answer to Who is the audience" in asked
    assert "How could it grow" not in asked and "Which database" not in asked
    assert "not in the material: Weekly" in model.asked[1][1]  # from Scout: nobody's name goes out
    (draft,) = await drafted(client)
    assert [s["label"].split(",")[0] for s in draft["sources"]] == ["GGD's own description", "#12", "Scout"]


async def test_a_draft_names_the_places_that_scout_found_for_it(client, db):
    from src.events import emit
    from src.scout import scans
    from src.scout.scan_rules import Claim, Place, Scan
    made = await live(client, db)
    today = datetime.now(timezone.utc).date()

    def place(name, kind="community", promotion="limited", rules="Share it in the Friday thread"):
        def claim(quote):
            return Claim(quote=quote, url="https://f.example.com/rules", page="Rules", read_on=today, whole=True)
        return Place(name=name, kind=kind, url="https://f.example.com", named_by=2, what=claim(f"{name} is for bowhunters"),
                     fit=None, rules=claim(rules) if rules else None, promotion=promotion)

    async def scan(private=False):
        found = Scan(kind="growth", project="GGD", name="Gear Tales", on=today, result="good", notes=[], about="", searches=[],
                     pages_read=3, private=private, models=["m"], places=[
                         place("Bow Forum"), place("No Ads Forum", promotion="forbidden"), place("Quiet Forum", rules=None),
                         place("Site List", kind="directory")])
        await emit(scans.KIND, scans.EVENT_SOURCE, project_id=uuid.UUID(made["id"]), payload=found.model_dump(mode="json"))

    async def next_draft(model):
        await promotion.look(model)
        draft = next(d for d in await drafted(client) if d["state"] == "waiting")
        await client.post(f"/api/approvals/{draft['key']}/reject")
        await week_later(db)
        return draft
    await scan()
    post = await next_draft(model := Model())
    assert "Bow Forum is for bowhunters" in model.asked[0][1] and len(post["sources"]) == 1  # a post goes to his own accounts
    forum = await next_draft(model := Model("Bow Forum has it: [link]", GOOD))
    assert "not in the material: Forum" in model.asked[1][1] and "Friday thread" not in model.asked[0][1]
    assert [(s["label"].split(": ")[1], s["text"], s["url"]) for s in forum["sources"][1:]] == [
        ("Bow Forum", "On promotion it says: Share it in the Friday thread", "https://f.example.com"),
        ("Quiet Forum", "It wasn't found what it says about promotion", "https://f.example.com")]
    await scan(private=True)
    email = await next_draft(model := Model())
    assert "bowhunters" not in model.asked[0][1] and len(email["sources"]) == 1


# ── The job ───────────────────────────────────────────────────────

async def test_the_job_says_how_it_went_on_the_page(client, db, monkeypatch):
    from src.scheduler.jobs import JOBS, SKIPPED
    assert "ventures-promotion" in [job.id for job in JOBS]
    assert await promotion.run_job(Model()) == SKIPPED  # no live project
    await live(client, db)
    await live(client, db, key="DCL", name="Cut List", live_url=None)
    assert await promotion.run_job(Model()) is None
    key = (await drafted(client))[0]["key"]

    async def lines():
        # Without newsletter.py's own, which are off here
        return [line["text"] for line in role_of(await page(client), "cmo")["lines"]][:-1]
    assert await lines() == [f"GGD: {key} drafted at the last look.", "DCL: nothing new, it has no live address that can go in a draft."]
    await client.post(f"/api/approvals/{key}/reject")
    await week_later(db)
    await promotion.run_job(Model(error=llm.GpuHeldError("the GPU is held")))
    assert (await lines())[-1] == "The last look stopped early: the GPU is held. It looks again tomorrow."
    monkeypatch.setattr(get_settings(), "ventures_promotion", False)
    assert await promotion.run_job(Model()) == SKIPPED
    assert await lines() == ["Promotion suggestions are off (VENTURES_PROMOTION=false)."]


async def test_the_job_waits_while_apex_is_paused(client, db):
    from src.scheduler.jobs import SKIPPED
    await live(client, db)
    await client.post("/api/control/pause")
    assert await promotion.run_job(Model()) == SKIPPED and await drafted(client) == []


async def test_by_hand_it_prints_and_files_only_when_told(client, db, monkeypatch, capsys):
    args = lambda *given: promotion.argparse.Namespace(key=given[0], save=given[1])  # noqa: E731
    assert await promotion._main(args("GGD", False)) == 1 and "no live project GGD" in capsys.readouterr().out
    await live(client, db)
    monkeypatch.setattr(promotion, "_model", Model)
    assert await promotion._main(args("ggd", False)) == 0
    out = capsys.readouterr().out
    assert LINKED in out and "Nothing was filed." in out and await drafted(client) == []
    assert await promotion._main(args("ggd", True)) == 0
    assert f"filed as {(await drafted(client))[0]['key']}" in capsys.readouterr().out
