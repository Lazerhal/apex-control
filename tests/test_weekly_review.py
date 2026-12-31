"""Oracle's weekly review (src/weekly_review.py), with a real database and a real git repo. The model
and Telegram are faked."""
import json
import os
import subprocess
import uuid
from datetime import datetime, timedelta, timezone

import pytest

import src.night_batch  # noqa: F401 (the job needs it: loaded before llm.RoutedModel is faked)
from src import llm, supervisor, weekly_review
from src.config import get_settings
from src.events import emit
from src.scheduler.jobs import JOBS, SKIPPED
from src.weekly_review import (
    DONE, INFO, OPEN, Fact, Material, Section, cited_numbers, gather, loose_numbers, plain_headline, write,
)
from tests.test_austin_projects import bot, send  # noqa: F401 (fixture)
from tests.test_auto_handoff import Repo
from tests.test_reports import change, task
from tests.test_reports import repo as github_read


def ref(key, name):
    return weekly_review.TaskBoardProject(id=uuid.uuid4(), apex_id="SAAS-001", key=key, name=name)


APX, GGD, NOKEY = ref("APX", "APEX Control"), ref("GGD", "Gear Game"), ref(None, "APEX")

FACTS = [
    (DONE, Fact("APX: task done: Fix the checkout button", APX)),                   # 1
    (DONE, Fact("GGD: merged #23: The newsletter form is in the footer", GGD)),     # 2
    (OPEN, Fact("GGD: CI is failing on the default branch", GGD)),                  # 3
    (OPEN, Fact("APX: high task to do: Write the runbook for `apex-deploy`", APX)),  # 4
    (OPEN, Fact("3 approval requests wait for your answer")),                       # 5
]
MATERIAL = Material(FACTS, [APX, GGD, NOKEY])

GOOD = """Headline: APX got its checkout and GGD its newsletter form [1, 2]
This week:
- APX has its checkout button fixed [1]
- GGD has the newsletter form in the footer since #23 [2]
Next week:
- Get GGD's CI passing again [3]
- Write the runbook for `apex-deploy` in APX [4]"""


class FakeModel:
    model = "qwen3:14b"

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    async def complete(self, system, user, *, task_type, sensitive, project_id=None):
        assert sensitive, "the projects' titles may only go to the local model"
        assert task_type == "oracle.weekly_review"
        self.asked.append(user)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


# ── The checks ────────────────────────────────────────────────────

def test_a_good_answer_is_kept_whole():
    words = MATERIAL.read(GOOD)
    assert words.problems == []
    assert words.headline.text == "APX got its checkout and GGD its newsletter form"
    assert words.headline.facts == [FACTS[0][1].text, FACTS[1][1].text]
    assert [(p.text, p.facts) for p in words.points] == [
        ("APX has its checkout button fixed", [FACTS[0][1].text]),
        ("GGD has the newsletter form in the footer since #23", [FACTS[1][1].text])]
    # The marks for code are gone
    assert [p.text for p in words.plan] == [
        "Get GGD's CI passing again", "Write the runbook for apex-deploy in APX"]


@pytest.mark.parametrize("line, problem", [
    ("APX has its checkout button fixed", "no fact numbers"),
    ("APX has its checkout button fixed [9]", "there is no fact 9"),
    ("APX has its checkout button fixed [0]", "there is no fact 0"),
    ("APX has its checkout button fixed in `cart.ts` [1]", "not in the facts it is from: cart.ts"),
    ("APX has #24 now [1]", "not in the facts it is from: 24"),
    ("12 buttons were fixed in APX [1]", "not in the facts it is from: 12"),
    ("GGD merged 23 changes [2]", "beside your text: 23"),  # the 23 is a pull request's
    ("Two buttons were fixed in APX [1]", "give no counts"),
    ("Forty percent of APX moved [1]", "give no counts"),
    # A true sentence about the wrong project, by its key and by its name
    ("GGD has its checkout button fixed [1]", "names GGD, but its facts are not about that project"),
    ("Gear Game has its checkout button fixed [1]", "names GGD, but its facts"),
    # Something open is called finished, also with something finished beside it
    ("GGD's CI is fixed [3]", 'says "fixed", but it is also from something still open'),
    ("The approval requests are done [5]", 'says "done"'),
    ("GGD shipped its CI [2, 3]", 'says "shipped"'),
    ("APX added the runbook for `apex-deploy` [4]", 'says "added"'),
    ("APX has the runbook for `apex-deploy` ready [4]", 'says "ready"'),
    ("The runbook of apx built [4]", 'says "built"'),
    ("The checkout button of ggd [1]", "names GGD"),
    ("APX has news at https://example.com [1]", "there may be no links"),
    ("APX " + "very " * 80 + "[1]", "too long"),
])
def test_a_sentence_the_facts_do_not_bear_out_is_left_out(line, problem):
    words = MATERIAL.read(f"Headline: {line}\nThis week:\n- {line}\nNext week:\n- Look at GGD's CI [3]")
    assert words.points == [] and problem in words.problems[1]
    assert words.headline is None and f"the headline: {words.problems[1]}" == words.problems[0] \
        or problem == "too long"
    assert len(words.plan) == 1, "the others are kept"


def test_a_plan_is_made_of_what_is_still_open():
    words = MATERIAL.read("Headline: A week [1]\nThis week:\n- The checkout button of APX is fixed [1]\n"
                          "Next week:\n- Fix the checkout button of APX [1]\n"
                          "- Get GGD's CI fixed [3]\n"
                          "- GGD's CI was fixed [3]\n- GGD fixed its CI [2, 3]")
    # "Get it fixed" claims nothing; "was fixed" does
    assert [p.text for p in words.plan] == ["Get GGD's CI fixed"]
    assert "nothing it is from is open" in words.problems[0]
    assert ['says "fixed"' in problem for problem in words.problems[1:]] == [True, True]


STATES = Material([
    *FACTS,
    (OPEN, Fact("APX: needs attention: its spec is 40% complete, no commit for 31 days", APX, True)),    # 6
    (OPEN, Fact("GGD: new high finding: The sitemap is gone", GGD, True)),                               # 7
    (OPEN, Fact("APX: pull request #12 untouched for 9 days: Say when a build is done", APX)),           # 8
    (DONE, Fact("APX: task done: Fix failing login", APX)),                                              # 9
], [APX, GGD, NOKEY])


@pytest.mark.parametrize("line, problem", [
    # Something open is called solved or fine, in whatever tense
    ("GGD's CI passes again [3]", 'says "passes"'), ("GGD's CI works [3]", 'says "works"'),
    ("GGD's CI is healthy on the default branch [3]", 'says "healthy"'),
    ("GGD's CI is back [3]", 'says "back"'), ("GGD's CI is unblocked [3]", 'says "unblocked"'),
    ("GGD's CI was failing and has a green run [3]", 'says "green"'),
    ("GGD's CI is no longer failing [3]", 'says "no"'), ("GGD's CI isn't failing [3]", 'says "isn\'t"'),
    ("GGD's CI stopped failing [3]", 'says "stopped failing"'),
    # Whatever marks are around it
    ("GGD's CI is **clean** but still needs a look [3]", 'says "is clean"'),
    ("GGD's CI is _clean_ but still needs a look [3]", 'says "is clean"'),
    ("GGD's CI is *now* live but still needs a look [3]", 'says "now live"'),
    ("Nothing in APX waits for an answer [4, 5]", 'says "Nothing"'),
    # Its own words, but not as it says them
    ("APX's spec is complete [6]", 'says "complete"'), ("The build is done in APX [8]", 'says "done"'),
    # Nothing in it says that it is open
    ("GGD has a CI fix [3]", "doesn't say that it is"), ("APX has the runbook [4]", "doesn't say that it is"),
    # Something finished is called broken, or better than its fact says
    ("APX's login is failing [9]", 'says "failing"'), ("APX's checkout button is still broken [1]", 'says "still"'),
    ("GGD's form isn't in the footer [2]", 'says "isn\'t"'), ("GGD's form works [2]", 'says "works"'),
])
def test_a_sentence_says_how_things_stand_as_its_facts_do(line, problem):
    kept, (wrong,) = STATES.sentence(line)
    assert kept is None and problem in wrong


@pytest.mark.parametrize("line", [
    "GGD is still blocked by its CI [3]", "GGD's CI failed and needs a look [3]",
    "GGD's CI needs to be fixed [3]", "GGD's CI is failing on the default branch [3]",
    "The runbook for `apex-deploy` in APX is still to do [4]", "Approval requests wait for your answer [5]",
    "APX's spec is 40% complete [6]", "APX has no commit for 31 days [6]", "GGD's sitemap is gone [7]",
    "Pull request #12 in APX is untouched for 9 days [8]", "APX's failing login is fixed [9]"])
def test_what_is_so_can_be_said(line):
    assert STATES.sentence(line)[1] == []


@pytest.mark.parametrize("line, kept", [
    ("Get GGD's CI green on the default branch [3]", True), ("Make GGD's CI work [3]", True),
    ("Fix GGD's CI so that it passes [3]", True), ("Complete the runbook in APX [4]", True),
    ("Merge APX's pull request #12 once the runbook is done [4, 8]", True),
    ("After the deploy, GGD's CI was fixed [3]", False), ("After the deploy GGD's CI was fixed [3]", False),
    ("GGD's CI passes [3]", False), ("GGD got its CI fixed [3]", False), ("GGD's CI has a fix [3]", False),
    ("Now that GGD's CI is fixed, write the runbook in APX [3, 4]", False),
])
def test_a_plan_says_what_to_do_and_not_that_it_is_done(line, kept):
    assert (STATES.sentence(line, planned=True)[0] is not None) == kept


def test_numbers_stand_as_they_do_in_the_facts():
    texts = ["GGD: merged #23: Fix 404 errors in Stage 5", "a 14-day trial for $5, 25% off", "waits for 9 days"]
    for fine in ("#23 fixes the 404 errors", "PR 23 is in", "pull request 23", "Stage 5 moved", "stage 5, too",
                 "a 14-day trial", "at $5", "25% off", "for 9 days", "qwen3 and v2.1"):
        assert loose_numbers(fine, texts) == [], fine
    for number, wrong in (("23", "merged 23 changes"), ("5", "5 changes"), ("$23", "$23 more"),
                          ("25", "25 tasks"), ("14", "14 tasks"), ("23%", "23% off"), ("9", "9 errors")):
        assert loose_numbers(wrong, texts) == [number], wrong


def test_a_code_index_is_no_fact_number():
    facts = [(DONE, Fact("APX: task done: Fix parts[0] crash", APX))]
    kept, problems = Material(facts, [APX]).sentence("APX no longer has the `parts[0]` crash [1][1]")
    assert problems == [] and kept.text == "APX no longer has the parts[0] crash"


def test_an_open_facts_own_words_claim_nothing():
    facts = [(OPEN, Fact("APX: high task to do: Say when a build is done", APX))]
    words = Material(facts, [APX]).read(
        "Headline: APX should say when a build is done [1]\nThis week:\n- Nothing is merged [1]")
    assert words.headline and "merged" in words.problems[0]


def test_the_longest_project_name_counts():
    # "APEX Control" is not the project that is called "APEX"
    assert MATERIAL.named("APEX Control and GGD moved") == [APX, GGD]
    assert MATERIAL.named("APEX moved, not APXS") == [NOKEY]
    assert MATERIAL.read("Headline: A week [1]\nThis week:\n- APEX Control has its checkout button fixed [1]\n"
                         "Next week:\n- Look at GGD's CI [3]").problems == []


def test_marks_are_taken_off_but_names_in_code_stay_whole():
    facts = [(DONE, Fact("APX: task done: Drop `**options` and `_last_` from run_job", APX))]
    kept, wrong = Material(facts, [APX]).sentence("**APX** dropped `**options` and `_last_` from _run_job_ [1]")
    assert wrong == [] and kept.text == "APX dropped **options and _last_ from run_job"


def test_a_plain_word_in_code_marks_is_still_a_claim():
    facts = [(DONE, Fact("GGD: task done: Clean up the `is_fixed` flag", GGD)),
             (OPEN, Fact("GGD: CI is failing on the default branch", GGD, True))]
    material = Material(facts, [GGD])
    for clean in ("`clean`", "`clean!`", "` clean.`"):
        assert 'says "is' in material.sentence(f"GGD's CI is {clean} but still needs a look [1, 2]")[1][0]
    assert material.sentence("GGD's CI still needs a look at `is_fixed` [1, 2]")[1] == []


def test_a_line_of_nothing_but_numbers_is_left_out():
    words = MATERIAL.read("Headline: [1]\nThis week:\n- [1]\n- ** ** [2]\nNext week:\n- [3]")
    assert words.headline is None and words.points == words.plan == []
    assert all("no words in it" in problem for problem in words.problems) and len(words.problems) == 4


def test_a_headline_names_its_facts_too():
    def problem(headline):
        return MATERIAL.read(f"Headline: {headline}").problems[0]
    assert problem("A good week").startswith("the headline: no fact numbers")
    # Another finished thing doesn't make this one finished
    assert 'says "shipped"' in problem("GGD shipped its CI [2, 3]")
    assert "names APEX" in problem("APEX had a good week [1]")
    assert "no line that starts with" in MATERIAL.read("What a week").problems[0]


@pytest.mark.parametrize("this, following", [
    ("This week:", "Next week:"), ("**This week:**", "**Next week:**"), ("## This week", "## Next week"),
    ("this week", "next week")])
def test_the_ways_a_model_writes_its_titles_and_numbers(this, following):
    words = MATERIAL.read(f"**Headline:** A week [1]\n{this}\n1. APX has its checkout button fixed (1)\n"
                          f"* GGD still needs a look [facts 2 and 3].\n{following}\n- Look at GGD's CI [3]")
    assert words.problems == [] and words.headline.text == "A week"
    assert len(words.points) == 2 and len(words.plan) == 1


def test_cited_numbers():
    assert cited_numbers(["3, 7"]) == [3, 7]
    assert cited_numbers(["2-4", "3 and 9"]) == [2, 3, 4, 9]
    assert cited_numbers(["4-2"]) == [4, 2] and cited_numbers(["1-9999"]) == [1, 9999]


def test_a_week_with_nothing_open_needs_no_plan():
    words = Material(FACTS[:2], [APX, GGD]).read(
        "Headline: A week [1]\nThis week:\n- APX has its checkout button fixed [1]\nNext week:\n- Nothing")
    assert len(words.points) == 1 and "no fact numbers" in words.problems[0]
    assert Material(FACTS[:2], [APX, GGD]).read(
        "Headline: A week [1]\nThis week:\n- APX has its checkout button fixed [1]").problems == []


# ── The facts ─────────────────────────────────────────────────────

@pytest.fixture
def checkout(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.commit("Long ago", when=datetime.now(timezone.utc) - timedelta(days=30))
    return repo


@pytest.fixture
async def apx(client, checkout):
    res = await client.post("/api/projects", json={
        "name": "APEX Control", "type": "infrastructure", "key": "APX", "stage": "active-development",
        "github_repo": "https://github.com/o/r", "local_path": str(checkout.path)})
    assert res.status_code == 201, res.text
    return res.json()


async def finding(db, project, title, severity="high", days=1, status="new"):
    await db.execute(
        """insert into recommendations (id, project_id, type, severity, title, rationale, status,
               generated_at) values ($1, $2, 'seo', $3, $4, 'why', $5, now() - make_interval(days => $6))""",
        uuid.uuid4(), uuid.UUID(project["id"]), severity, title, status, days)


def sections(week):
    return {section.title: [f.text for f in section.facts] for section in week.sections}


async def test_the_facts_of_a_week(client, db, apx, checkout):
    ggd = (await client.post("/api/projects", json={"name": "Gear Game", "type": "saas",
                                                    "key": "GGD"})).json()
    await task(db, apx, "Ship the checkout", status="done", done_hours=5)
    await task(db, apx, "Older", status="done", done_hours=24 * 9)
    await task(db, ggd, "Waiting on a key", status="blocked")
    await task(db, ggd, "Do this first", priority="critical")
    await change(db, apx, 1, "merged")
    await change(db, ggd, 2, "failed")
    await github_read(db, apx, ci="failure")
    checkout.merge(1, "Forge's own")  # change() gives APX-1 the address of PR 1: said once
    checkout.merge(114, "One cost figure everywhere")
    checkout.merge(115, "Costs carry through")
    await in_step(db, checkout)
    # Summed up by the overnight batch: its words stand for the title
    commit = checkout_head(checkout)
    await emit("change.summarized", "scribe", module="scribe", project_id=uuid.UUID(apx["id"]),
               payload={"commit": commit, "number": 115, "title": "Costs carry through",
                        "merged_at": datetime.now(timezone.utc).isoformat(), "files": 1, "files_read": 1,
                        "added": 1, "deleted": 0, "headline": "An edit on the Costs page shows everywhere",
                        "points": [], "model": "qwen3:14b"})
    await finding(db, ggd, "The sitemap is gone")
    await finding(db, ggd, "Out of money", severity="critical", days=2)
    await finding(db, ggd, "Small", severity="low")
    await finding(db, ggd, "Closed", status="done")
    await finding(db, ggd, "Long known", days=20)
    await db.execute("""insert into approval_requests (id, type, title, description, proposed_action,
        requested_by, expires_at) values (gen_random_uuid(), 'test.x', 'May I', 'why', '{}', 'tester',
        now() + interval '1 day')""")

    week = await gather()
    found = sections(week)
    assert found["Tasks done"] == ["APX: task done: Ship the checkout"]
    assert found["Forge requests merged"] == ["APX: Forge request APX-1 merged: make it better"]
    assert found["Changes merged"] == [
        "APX: merged #115: An edit on the Costs page shows everywhere",
        "APX: merged #114: One cost figure everywhere"]
    assert found["Stuck now"] == [
        "APX: CI is failing on the default branch", "1 approval request waits for your answer",
        "GGD: Forge request GGD-2 failed: make it better", "GGD: blocked task: Waiting on a key"]
    # That APX's CI is failing is said already
    assert found["Projects that need attention"] == [
        "APX: also to look at: its spec is 0% complete",
        "GGD: needs attention: 1 critical finding open, 1 critical task open, 1 task blocked, "
        "2 high findings open"]
    assert found["New serious findings"] == ["GGD: new critical finding: Out of money",
                                             "GGD: new high finding: The sitemap is gone"]
    assert found["Next up"] == ["GGD: critical task to do: Do this first"]
    assert "Income" not in found and week.unread == []
    numbers = {n.label: (n.now, n.before) for n in week.numbers}
    assert numbers["Tasks done"] == (1, 1) and numbers["Forge requests merged"] == (1, 0)
    assert numbers["Model spend"] == (0, 0)
    assert plain_headline(week).text == (
        "1 task done, 1 Forge request merged, 2 changes merged; 4 things stuck, 2 projects to look at, "
        "2 new serious findings.")


async def in_step(db, repo):
    """The GitHub ingestor saw the commit the checkout has."""
    await db.execute("update repo_activity set last_commit_sha = $1", checkout_head(repo))


def checkout_head(repo):
    return subprocess.run(["git", "-C", str(repo.path), "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True, env={"PATH": os.environ["PATH"]}).stdout.strip()


async def test_a_parked_project_is_left_out_and_a_shared_repo_counts_once(client, db, apx, checkout):
    twin = {"type": "saas", "local_path": str(checkout.path)}
    await client.post("/api/projects", json={"name": "Twin", "key": "TWN", **twin})
    parked = (await client.post("/api/projects", json={"name": "Batch", "key": "BAT", **twin})).json()
    await client.patch(f"/api/projects/{parked['id']}", json={"stage": "parked"})
    await task(db, parked, "Hidden", status="done", done_hours=1)
    checkout.merge(7, "Once")
    week = await gather()
    assert sections(week) == {"Changes merged": ["APX: merged #7: Once"]}
    assert "BAT" in [p.key for p in week.projects], "its name is still known as a project's"


async def test_busy_projects_take_turns(client, apx, checkout, tmp_path):
    other = Repo(tmp_path / "other")
    other.commit("Only one")
    await client.post("/api/projects", json={"name": "Other", "type": "saas", "key": "OTH",
                                             "local_path": str(other.path)})
    for n in range(weekly_review.MAX_MERGED + 2):
        checkout.commit(f"Step {n}")
    (section,) = (await gather()).sections
    assert len(section.facts) == weekly_review.MAX_MERGED
    assert section.total == weekly_review.MAX_MERGED + 3
    assert "Only one" in section.facts[1].text


async def test_income_and_keys(client, db, apx):
    for currency, net, kind in (("usd", 553, "sale"), ("jpy", 900, "sale"), ("usd", -100, "refund")):
        await db.execute(
            """insert into income_records (source, account, external_id, kind, occurred_at, currency,
                   amount_minor, net_minor)
               values ('stripe', 'a', gen_random_uuid()::text, $3, now(), $1, $2, $2)""",
            currency, net, kind)
    for key in ("sk-ant-api03-abcdefghijklmnopqrstuvwxyz012345", "nvapi-abcdefghijklmnopqrstuvwxyz"):
        await task(db, apx, f"Rotate {key}", status="done", done_hours=1)
    week = await gather()
    assert sections(week)["Income"] == ["900 JPY net from 1 sale", "4.53 USD net from 1 sale, 1 refund"]
    assert week.of(INFO), "shown beside the review, never given to the model"
    assert "JPY" not in Material.of(week).question()
    assert "abcdefghijklmnop" not in str(sections(week)["Tasks done"])


async def test_a_source_that_fails_costs_only_its_own_part(client, db, apx, checkout):
    await task(db, apx, "Ship it", status="done", done_hours=5)

    async def new_module(db, report):
        await db.execute(weekly_review.select(weekly_review.func.no_such_function()))

    async def nothing(db, report):
        return None

    async def its_own(db, report):
        return Section("Decisions", DONE, [weekly_review.fact("decided: Keep Grok", APX)], 1, "1 decision")
    week = await gather((new_module, weekly_review.tasks_done, nothing, its_own))
    assert week.unread == ["new module"]
    assert sections(week) == {"Tasks done": ["APX: task done: Ship it"],
                              "Decisions": ["APX: decided: Keep Grok"]}


@pytest.mark.parametrize("trouble", ["branch", "folder", "closed"])
async def test_a_checkout_that_cannot_be_read_is_named(client, db, apx, checkout, tmp_path, monkeypatch, trouble):
    other = Repo(tmp_path / "other")
    other.commit("Still here")
    await client.post("/api/projects", json={"name": "Other", "type": "saas", "key": "OTH",
                                             "local_path": str(other.path)})
    # Nothing is missing of a project without a repo
    await client.post("/api/projects", json={"name": "A plan", "type": "saas", "key": "PLN"})
    if trouble == "branch":
        await db.execute("update projects set primary_branch = 'nope' where key = 'APX'")
    elif trouble == "folder":
        await db.execute("update projects set local_path = '/nowhere' where key = 'APX'")
    else:
        real = weekly_review.folder_of_repo

        def folder_of_repo(project):
            if project.key == "APX":
                raise PermissionError
            return real(project)
        monkeypatch.setattr(weekly_review, "folder_of_repo", folder_of_repo)
    week = await gather()
    assert sorted(week.unread) == ["some projects' open pull requests", "what was merged into APX"]
    assert "Still here" in sections(week)["Changes merged"][0]


async def test_a_local_project_is_only_missing_when_its_folder_is(client, tmp_path):
    (tmp_path / "notes").mkdir()  # a folder without git: nothing is ever merged there
    for key, folder in (("NOT", tmp_path / "notes"), ("GON", tmp_path / "gone")):
        await client.post("/api/projects", json={"name": key, "type": "saas", "key": key,
                                                 "local_path": str(folder)})
    assert (await gather()).unread == ["what was merged into GON"]


async def test_forges_merges_are_never_said_twice(client, db, apx, checkout):
    for n in range(1, 23):  # the report lists 20 of them
        await change(db, apx, n, "merged")
        checkout.merge(n, f"Forge's {n}")
    checkout.merge(99, "By hand")
    # By the number it keeps, or by any address of the pull request
    await db.execute("update change_requests set pr_url = null, pr_number = 5 where pr_url like '%/pull/5'")
    await db.execute("update change_requests set pr_url = pr_url || '/files' where pr_url like '%/pull/6'")
    found = sections(await gather())
    assert found["Changes merged"] == ["APX: merged #99: By hand"]


async def test_a_checkout_behind_github_is_named(client, db, apx, checkout):
    checkout.merge(7, "Fetched")
    await github_read(db, apx)  # its newest commit is one the checkout doesn't have
    week = await gather()
    assert week.unread == ["all of what was merged into APX"]
    assert sections(week) == {"Changes merged": ["APX: merged #7: Fetched"]}
    # Also when a pull request's branch brought the commit: it isn't on main here
    checkout.git("checkout", "-q", "-b", "fetched")
    checkout.commit("On GitHub's main")
    await in_step(db, checkout)
    checkout.git("checkout", "-q", "main")
    assert (await gather()).unread == ["all of what was merged into APX"]
    # GitHub takes o/r and O/R for the same repo
    await db.execute("update projects set github_repo = 'https://github.com/O/R' where key = 'APX'")
    assert (await gather()).unread == ["all of what was merged into APX"]
    checkout.git("merge", "-q", "--ff-only", "fetched")
    assert (await gather()).unread == []
    await db.execute("update repo_activity set last_commit_sha = 'abc123'")
    # One from before the week changes nothing, and neither does another repo's
    await db.execute("update repo_activity set last_commit_at = now() - interval '9 days'")
    assert (await gather()).unread == []
    await db.execute("update repo_activity set last_commit_at = now(), repo = 'o/before'")
    assert (await gather()).unread == ["some projects' open pull requests"]


async def test_a_late_review_starts_where_the_last_one_ended(client, db, apx):
    async def days_covered(last_days_ago):
        await db.execute("delete from events")
        ended = datetime.now(timezone.utc) - timedelta(days=last_days_ago)
        await emit(weekly_review.KIND, "oracle", module="oracle", payload={
            "since": (ended - timedelta(days=7)).isoformat(), "until": ended.isoformat(),
            "headline": {"text": "x"}, "points": [], "plan": [], "numbers": [], "parts": [], "model": None})
        week = await gather()
        return (week.until - week.since) / timedelta(days=1)
    await task(db, apx, "In between", status="done", done_hours=24 * 7 + 12)
    assert round(await days_covered(8), 2) == 8
    assert "Tasks done" in sections(await gather())
    # One written by hand in the week takes nothing away from it
    assert await days_covered(3) == 7
    # A Monday without one: the week that is in no review is in this one, and it says so
    assert round(await days_covered(14), 2) == 14
    text = weekly_review.message(await write(FakeModel("No.", "No.")))
    assert text.splitlines()[1] == "It covers 14 days, since the one before it was more than a week ago."
    assert "In numbers (the 14 days before):" in text and "what happened from" not in text
    # So long ago that even this one can't cover it
    assert await days_covered(60) == 31
    ended, since = (weekly_review._day(datetime.now(timezone.utc) - timedelta(days=d)) for d in (60, 31))
    assert f"what happened from {ended} to {since}, too long ago for this one" in (await gather()).unread


async def test_the_week_before_is_counted_like_this_one(client, db, apx):
    # Merged without a finishing time: the report goes by when the request last changed
    for n, days in ((1, 1), (2, 9), (3, 9)):
        await change(db, apx, n, "merged")
        await db.execute("""update change_requests set finished_at = null,
            updated_at = now() - make_interval(days => $2) where pr_url like '%/pull/' || $1::text""",
                         str(n), days)
    numbers = {n.label: (n.now, n.before) for n in (await gather()).numbers}
    assert numbers["Forge requests merged"] == (1, 2)


async def test_next_up_says_how_many_there_are(client, db, apx):
    for n in range(12):
        await task(db, apx, f"To do {n}", priority="high")
    await task(db, apx, "Can't be done now", priority="high", status="blocked")
    (section,) = [s for s in (await gather()).sections if s.title == "Next up"]
    assert (len(section.facts), section.total) == (10, 12)


async def test_nothing_found_is_not_nothing_there(client, db, apx):
    week = await gather()
    assert week.unread and week.sections == []
    assert plain_headline(week).text == (
        "Nothing was finished; nothing is stuck, as far as APEX could read.")
    # Nor is what was found all there is
    await task(db, apx, "Ship it", status="done", done_hours=5)
    await task(db, apx, "Waiting on a key", status="blocked")
    assert plain_headline(await gather()).text == (
        "1 task done; 1 thing stuck, as far as APEX could read.")


def test_failing_ci_is_worded_as_on_the_reports_page():
    from src.api.routers.reports import project_health
    fine = {"stage": "live", "completeness": 100, "doc_sync": None, "freshness_warning": False,
            "critical_tasks": 0, "blocked_tasks": 0, "critical_findings": 0, "high_findings": 0,
            "github": None, "last_commit_at": None, "cost_flag": "", "now": datetime.now(timezone.utc)}
    assert project_health(ci="failure", **fine) == ("attention", [weekly_review.CI_FAILING])


# ── The review ────────────────────────────────────────────────────

WORDS = """Headline: The checkout shipped [1]
This week:
- APX has its checkout [1]
Next week:
- Write the runbook in APX [2]"""


@pytest.fixture
async def small_week(client, db, apx, checkout):
    await github_read(db, apx)
    await in_step(db, checkout)
    await task(db, apx, "Ship the checkout", status="done", done_hours=5)
    await task(db, apx, "Write the runbook", priority="high")


async def test_the_models_words_are_kept_with_their_facts(small_week):
    model = FakeModel(WORDS)
    review = await write(model)
    (question,) = model.asked
    assert "1. APX: task done: Ship the checkout" in question
    assert "Open now:\n2. APX: high task to do: Write the runbook" in question
    assert (review.headline.text, review.model, review.note) ==("The checkout shipped", "qwen3:14b", None)
    assert review.points[0].facts == ["APX: task done: Ship the checkout"]
    assert review.plan[0].text == "Write the runbook in APX"
    assert review.until - review.since == timedelta(days=7)


async def test_a_bad_answer_is_asked_for_once_more(small_week):
    bad = WORDS.replace("[1]", "[1] and [7]").replace("The checkout shipped", "All 12 went well")
    model = FakeModel(bad, WORDS)
    review = await write(model)
    assert "Your last answer had these problems" in model.asked[1]
    assert "- there is no fact 7" in model.asked[1]
    assert review.headline.text =="The checkout shipped" and len(review.points) == 1


async def test_the_best_of_two_answers_is_kept(small_week):
    # The second try loses the plan the first one had right
    model = FakeModel(WORDS.replace("[1]", ""), WORDS.replace("[2]", ""))
    review = await write(model)
    assert len(review.points) == 1 and len(review.plan) == 1 and review.model
    assert review.points[0].facts and review.plan[0].facts


async def test_the_first_answer_stands_when_the_second_fails(small_week):
    review = await write(FakeModel(WORDS.replace("[1]", ""), llm.ProviderError("local timed out")))
    assert review.model and review.points == [] and review.plan[0].text == "Write the runbook in APX"
    # What code wrote is not passed off as the model's
    assert review.headline.facts == []
    assert "which can be wrong, but for the headline: plain facts." in weekly_review.message(review)


@pytest.mark.parametrize("answers, note", [
    ([llm.GpuBusyError("the GPU is held")], "The local model gave no answer: the GPU is held"),
    (["I can't do that.", "No."], "Nothing the local model wrote passed the checks"),
])
async def test_without_the_model_the_review_is_plain_facts(small_week, answers, note):
    review = await write(FakeModel(*answers))
    assert (review.model, review.note, review.points) == (None, note, [])
    assert review.headline.text =="1 task done; nothing is stuck."
    assert [(p.text, p.facts) for p in review.plan] == [("APX: high task to do: Write the runbook", [])]
    text = weekly_review.message(review)
    assert "Tasks done:\n- APX: task done: Ship the checkout" in text
    assert text.endswith(f"Only plain facts this time. {note}.")


async def test_an_empty_week_asks_no_model(client):
    review = await write(FakeModel())
    assert review.headline.text =="Nothing was finished; nothing is stuck."
    assert review.plan == [] and review.note == "There was nothing to write about"


async def test_the_message(small_week, db, apx):
    await finding(db, apx, "The sitemap is gone")
    for n in range(7):
        await task(db, apx, f"Stuck {n}", status="blocked")
    review = await write(FakeModel(WORDS.replace("[2]", "[8]")))
    review.unread = ["what was merged into APX"]
    text = weekly_review.message(review)
    assert text.startswith("📋 Oracle's weekly review, ")
    assert "\n\nThe checkout shipped\n\nThis week:\n- APX has its checkout\n\nStuck now:\n" in text
    assert text.count("- APX: blocked task: Stuck") == 5 and (
        "… and 2 more\n\nNew serious findings:\n- APX: new high finding: The sitemap is gone\n\n"
        "Next week:\n- Write") in text
    assert ("In numbers (the week before):\ntasks done 1 (0), tasks added 9 (0), forge requests merged 0 (0)"
            in text)
    assert "model spend $0.00 ($0.00)" in text
    assert "missing here: what was merged into APX" in text
    assert "local model (qwen3:14b), which can be wrong" in text


# ── The job, the API, /weekly review and by hand ──────────────────

@pytest.fixture
def sent(monkeypatch):
    messages = []

    async def send(token, chat, text):
        messages.append((chat, text))
        return True
    monkeypatch.setattr(supervisor, "send", send)
    return messages


@pytest.fixture
def model(monkeypatch):
    fake = FakeModel(WORDS)
    monkeypatch.setattr(llm, "RoutedModel", lambda name, key, **options: fake)
    return fake


async def test_the_job_keeps_and_sends_the_review(client, db, bot, small_week, sent, model):  # noqa: F811
    assert (await client.get("/api/weekly/reviews")).json() == []
    assert "The first one comes on Monday" in await send(bot, "/weekly review")
    assert await weekly_review.run_job() is None
    row = await db.fetchrow("select source, module, project_id, payload from events where kind = $1",
                            weekly_review.KIND)
    assert (row["source"], row["module"], row["project_id"]) == ("oracle", "oracle", None)
    ((chat, text),) = sent
    assert chat == "1" and "The checkout shipped" in text
    (stored,) = (await client.get("/api/weekly/reviews")).json()
    assert stored["message"] == text and stored["points"][0]["facts"]
    assert await send(bot, "/weekly review") == text
    assert (await send(bot, "/weekly REVIEW")) == text
    assert (await send(bot, "/weekly 7")).startswith("Last 7 days (")


async def test_the_newest_review_comes_first_and_others_payloads_are_skipped(client, small_week, sent, model):
    model.answers = [WORDS, WORDS.replace("The checkout shipped", "Again")]
    await weekly_review.run_job()
    await weekly_review.run_job()
    for _ in range(25):
        await emit(weekly_review.KIND, "oracle", module="oracle", payload={"headline": "not one"})
    found = (await client.get("/api/weekly/reviews", params={"limit": 5})).json()
    assert [r["headline"]["text"] for r in found] == ["Again", "The checkout shipped"]
    # Also when only the newest is asked for, as Austin does
    assert (await client.get("/api/weekly/reviews")).json()[0]["headline"]["text"] == "Again"
    assert (await client.get("/api/weekly/reviews", params={"limit": 0})).status_code == 422
    assert (await client.get("/api/weekly/reviews", params={"limit": 53})).status_code == 422


async def test_a_review_that_did_not_arrive_fails_the_job(client, db, small_week, monkeypatch, model):
    async def refused(token, chat, text):
        return False
    monkeypatch.setattr(supervisor, "send", refused)
    with pytest.raises(RuntimeError, match="did not reach Telegram"):
        await weekly_review.run_job()
    assert len((await client.get("/api/weekly/reviews")).json()) == 1, "the page has it"


async def test_the_rest_is_sent_after_a_piece_that_failed(small_week, monkeypatch, model):
    tried = []

    async def first_refused(token, chat, text):
        tried.append(text)
        return len(tried) > 1
    monkeypatch.setattr(supervisor, "send", first_refused)
    monkeypatch.setattr(weekly_review, "message", lambda review: "\n".join(["x" * 3000, "y" * 3000, "z" * 3000]))
    with pytest.raises(RuntimeError, match="did not reach Telegram whole"):
        await weekly_review.run_job()
    assert [text[0] for text in tried] == ["x", "y", "z"]


async def test_a_review_that_cannot_be_stored_is_still_sent(small_week, sent, model, monkeypatch):
    async def lost(*args, **kwargs):
        return None
    monkeypatch.setattr(weekly_review, "emit", lost)
    with pytest.raises(RuntimeError, match="could not be stored"):
        await weekly_review.run_job()
    assert len(sent) == 1


async def test_it_can_be_turned_off(monkeypatch, sent, model, capsys):
    monkeypatch.setattr(get_settings(), "weekly_review", False)
    assert await weekly_review.run_job() == SKIPPED
    assert sent == [] and model.asked == []


async def test_reviews_need_a_login(anon):
    assert (await anon.get("/api/weekly/reviews")).status_code == 401


def test_the_job_runs_on_monday_morning():
    from zoneinfo import ZoneInfo
    (job,) = [job for job in JOBS if job.id == "weekly-review"]
    zone = ZoneInfo("America/Chicago")
    after = datetime(2026, 12, 31, 12, tzinfo=zone)
    assert job.trigger(zone).get_next_fire_time(None, after) == datetime(2027, 1, 4, 7, 15, tzinfo=zone)
    # Both questions at their longest
    assert job.timeout_seconds > 2 * (15 * 60 + llm.MODELS["local"].deadline)
    assert job.run is not weekly_review.run_job, "loaded only when it runs"


async def test_by_hand(client, small_week, sent, model, capsys, monkeypatch):
    from argparse import Namespace
    model.answers = [WORDS, WORDS, WORDS]
    assert await weekly_review._main(Namespace(show=True, save=False)) == 0
    assert "There is no weekly review yet." in capsys.readouterr().out
    assert await weekly_review._main(Namespace(show=False, save=False)) == 0
    out = capsys.readouterr().out
    assert "The checkout shipped" in out and "Tasks done (1):\n- APX: task done: Ship the checkout" in out
    assert sent == [] and (await client.get("/api/weekly/reviews")).json() == [], "nothing is kept"
    assert await weekly_review._main(Namespace(show=False, save=True)) == 0
    assert len(sent) == 1 and capsys.readouterr().out == "Written, kept and sent.\n"
    assert await weekly_review._main(Namespace(show=True, save=False)) == 0
    assert "The checkout shipped" in capsys.readouterr().out
    monkeypatch.setattr(get_settings(), "telegram_bot_token", "")
    assert await weekly_review._main(Namespace(show=False, save=True)) == 0
    assert len(sent) == 1 and "Written and kept, not sent" in capsys.readouterr().out


def test_an_old_payload_can_still_be_read():
    """What the first version stores: a field added later needs a default."""
    weekly_review.WeeklyReview.model_validate(json.loads("""{
        "since": "2026-12-28T13:15:00Z", "until": "2027-01-04T13:15:00Z", "headline": {"text": "x"},
        "points": [], "plan": [], "numbers": [{"label": "Tasks done", "now": 1, "before": null}],
        "parts": [{"title": "Tasks done", "state": "done", "lines": ["x"], "total": 1}],
        "model": null}"""))
