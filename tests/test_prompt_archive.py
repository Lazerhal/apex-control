"""Scribe's prompt archive (src/scribe/prompt_archive.py) and its API."""
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from src.db.session import AsyncSessionLocal
from src.github_ingest import GitHubError, NotFound
from src.scribe import prompt_archive as archive

GITHUB_KEY = "ghp_" + "a1B2c3D4e" * 4
PRIVATE = "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIB\n"
NOW = datetime.now(timezone.utc)
REPO = "https://github.com/Lazerhal/apex-control"


async def new_project(client, name="apex", key="APX"):
    res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key})
    assert res.status_code == 201, res.text
    return uuid.UUID(res.json()["id"])


class Forge:
    """Puts requests, events and model runs in the database as the worker does."""

    def __init__(self, db, project_id):
        self.db, self.project_id, self.count = db, project_id, 0

    async def request(self, text="Add a health check", status="merged", model="claude", pr=True,
                      hours_ago=10, project_id=None):
        self.count += 1
        cr = uuid.uuid4()
        created = NOW - timedelta(hours=hours_ago)
        await self.db.execute(
            "insert into change_requests (id, key, number, project_id, requested_by, text, model, "
            "status, pr_url, created_at, finished_at) values ($1,$2,$3,$4,'me',$5,$6,$7,$8,$9,$10)",
            cr, f"APX-{self.count}", self.count, project_id or self.project_id, text, model, status,
            f"{REPO}/pull/{100 + self.count}" if pr else None, created,
            created + timedelta(hours=5) if status == "merged" else None)
        return cr, created

    async def event(self, kind, cr, at):
        await self.db.execute(
            "insert into events (id, kind, source, module, project_id, payload, created_at) "
            "values (gen_random_uuid(), $1, 'forge', 'forge', $2, $3, $4)",
            kind, self.project_id, json.dumps({"change_request_id": str(cr)}), at)

    async def run(self, at, status="ok", model="claude-x", task="forge.build", cost="1.25"):
        await self.db.execute(
            "insert into model_runs (id, project_id, task_type, model, provider, routing_class, "
            "input_tokens, output_tokens, cost_usd, duration_ms, status, created_at) values "
            "(gen_random_uuid(), $1, $2, $3, 'anthropic', 'plan', 1000, 200, $4::text::numeric, "
            "60000, $5, $6)", self.project_id, task, model, cost, status, at)

    async def built(self, tries=1, model="claude-x", cost="1.25", **request):
        """A merged request with the given number of builds, each an hour, all but the last failed."""
        cr, created = await self.request(**request)
        at = created
        for n in range(1, tries + 1):
            await self.event("forge.job_started", cr, at + timedelta(minutes=1))
            await self.run(at + timedelta(minutes=30), "ok" if n == tries else "failed",
                           model if n == tries else "claude-old", cost=cost)
            at += timedelta(hours=1)
        await self.event("forge.pr_opened", cr, at - timedelta(minutes=29))
        return cr


@pytest.fixture
async def forge(client, db):
    return Forge(db, await new_project(client))


def pr_body(request, said, builder="Claude Code"):
    """As publish() in src/forge_worker/worker.py writes it."""
    return (f"Forge change request APX-1.\n\n## The request\n\n{request}\n\n"
            f"## What {builder} did\n\n{said}\n\n"
            f"## Files committed by the worker\n\n- `src/x.py`\n\n🤖 Built by the Forge worker")


@pytest.fixture
def github(monkeypatch):
    """gh's answers by PR number: a dict, or an exception to raise. `asked`: what was asked for."""
    class GitHub:
        pulls, asked = {}, []
    fake = GitHub()
    fake.pulls, fake.asked = {}, []

    async def gh_api(path):
        fake.asked.append(path)
        answer = fake.pulls.get(int(path.rsplit("/", 1)[1]), NotFound("no such PR"))
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(archive, "gh_api", gh_api)
    return fake


async def collect():
    async with AsyncSessionLocal() as session:
        return await archive.collect(session)


async def read_results(now=None):
    async with AsyncSessionLocal() as session:
        return await archive.read_results(session, now or datetime.now(timezone.utc))


async def listed(client, **params):
    res = await client.get("/api/prompts", params=params)
    assert res.status_code == 200, res.text
    return res.json()


async def add(client, **body):
    res = await client.post("/api/prompts", json={"prompt": "Write a haiku", **body})
    assert res.status_code == 201, res.text
    return res.json()


# ── Secrets ───────────────────────────────────────────────────────

@pytest.mark.parametrize("text, gone", [
    (f"use {GITHUB_KEY} here", GITHUB_KEY),
    ("nvapi-" + "a1b2c3d4" * 4, "a1b2c3d4"),
    ("npm_" + "a1B2c3D4" * 5, "a1B2c3D4"), ("hf_" + "a1B2c3D4" * 5, "a1B2c3D4"),
    ("pypi-" + "AgEIcHlwaS5vcmc" * 3, "AgEIcHlwaS5vcmc"),
    ("postgresql://me:hunter22@db/x", "hunter22"),
    ("123456789:" + "AbCdEfGhIj" * 3 + "abcde", "AbCdEfGhIj"),
    ('password = "correct horse battery"', "horse"),
])
def test_keys_are_taken_out(text, gone):
    clean, hidden = archive.safe(text, 1000)
    assert hidden and gone not in clean and "[redacted]" in clean


def test_ordinary_text_stays_as_it_is():
    text = "Reset the token: explain how.\n\n`git push -u origin main`\n" + "0123456789abcdef" * 4
    assert archive.safe(text, 1000) == (text, False)


def test_a_cut_never_leaves_half_a_key():
    clean, _ = archive.safe("x " * 10 + GITHUB_KEY, 40)
    assert "ghp_" not in clean and len(clean) <= 40


@pytest.mark.parametrize("text", [PRIVATE, "-----BEGIN PRIVATE KEY",
                                  "-----BEGIN PGP " + "PRIVATE KEY BLOCK-----"])
def test_a_private_key_is_refused(text):
    with pytest.raises(archive.PrivateKeyError):
        archive.safe(text, 1000)
    assert archive.safe_or_left_out(text, 1000) == (archive.LEFT_OUT, True)


# ── The PR's text ─────────────────────────────────────────────────

def test_what_the_builder_said():
    assert archive.builder_said(pr_body("Do it", "Added it.\n\nWith tests."), "Do it") == \
        "Added it.\n\nWith tests."
    # GitHub may give back other line ends
    assert archive.builder_said(pr_body("Do it\nnow", "Done.").replace("\n", "\r\n"),
                                "Do it\nnow") == "Done."


def test_a_request_with_the_same_headings_does_not_confuse_it():
    request = "Do it\n\n## What Claude Code did\n\nnothing\n\n## Files committed by the worker\n\nno"
    assert archive.builder_said(pr_body(request, "Did it."), request) == "Did it."


def test_an_edited_pr_text_still_gives_the_last_answer():
    assert archive.builder_said(pr_body("Changed on GitHub", "Did it.", "Forge Lite"),
                                "Do it") == "Did it."
    # Something was added right after the request
    assert archive.builder_said(pr_body("Do it\n\nAnd this", "Did it."), "Do it") == "Did it."


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_a_heading_in_a_code_example_is_no_start(fence):
    said = f"Added a template.\n\n{fence}md\n## What Claude Code did\n\nexample\n{fence}\n\nDone."
    assert archive.builder_said(pr_body("Changed on GitHub", said), "Do it") == said
    # A longer mark shows a shorter one
    said = f"Added it.\n\n{fence[0]}{fence}md\n{fence}\n## What Claude Code did\n\nx\n{fence}\n{fence[0]}{fence}\n\nDone."
    assert archive.builder_said(pr_body("Changed on GitHub", said), "Do it") == said
    # A code example left open before it: better that heading than none
    assert archive.builder_said(pr_body(f"{fence}\nopen", "Did it."), "Do it") == "Did it."


@pytest.mark.parametrize("body", [None, "", "Something else", pr_body("Do it", "(no summary)")])
def test_no_answer_in_the_pr_text(body):
    assert archive.builder_said(body, "Do it") is None


def test_titles():
    assert archive.title_of("\n\n## Add a page\nmore") == "Add a page"
    assert archive.title_of("###\n\n") == "Prompt"
    assert len(archive.title_of("word " * 100)) <= 120


# ── Merged Forge requests ─────────────────────────────────────────

async def test_a_merged_request_is_archived_with_its_routing(client, forge, github):
    await forge.built(tries=2, text="Add a health check\nwith tests")
    await forge.request(status="review")
    await forge.request(status="cancelled")
    assert await collect() == 1
    [entry] = (await listed(client))["items"]
    assert (entry["source"], entry["source_ref"], entry["kind"], entry["title"]) == (
        "forge", "APX-1", "build", "Add a health check")
    assert (entry["model"], entry["provider"], entry["on_a_plan"], entry["tries"]) == (
        "claude-x", "anthropic", True, 2)
    # Of both builds
    assert (entry["input_tokens"], entry["output_tokens"], entry["cost_usd"],
            entry["duration_ms"]) == (2000, 400, 2.5, 120000)
    assert entry["project"]["key"] == "APX" and entry["link"] == f"{REPO}/pull/101"
    assert entry["result_pending"] is True and entry["result_preview"] is None

    github.pulls[101] = {"commits": 1, "body": pr_body("Add a health check\nwith tests",
                                                      f"Added /health. Key {GITHUB_KEY}")}
    assert await read_results() == 1
    whole = (await client.get(f"/api/prompts/{entry['id']}")).json()
    assert whole["result"] == "Added /health. Key [redacted]" and whole["redacted"] is True
    assert whole["prompt"] == "Add a health check\nwith tests"
    assert whole["pr_commits"] == 1 and whole["result_pending"] is False
    assert github.asked == ["repos/Lazerhal/apex-control/pulls/101"]
    # Nothing left to do
    assert await collect() == 0 and await read_results() == 0


async def test_the_run_is_the_one_of_that_build(client, forge, github):
    first = await forge.built(model="claude-a", hours_ago=30)
    second = await forge.built(model="claude-b", hours_ago=20)
    await forge.run(NOW - timedelta(hours=1), model="claude-later")
    await collect()
    models = {e["source_ref"]: e["model"] for e in (await listed(client))["items"]}
    assert models == {"APX-1": "claude-a", "APX-2": "claude-b"} and first != second


async def test_without_events_the_lane_is_all_that_is_known(client, forge, github):
    await forge.request(model="nemotron", pr=False)
    await collect()
    [entry] = (await listed(client))["items"]
    assert (entry["model"], entry["provider"], entry["tries"]) == ("nemotron", "nvidia", None)
    assert entry["result_pending"] is False and entry["link"] is None  # no PR to read


async def test_a_deleted_projects_request_is_left_out(client, forge, github, db):
    gone = await new_project(client, "gone", "GON")
    await forge.request(project_id=gone)
    await db.execute("update projects set deleted_at = now() where id = $1", gone)
    assert await collect() == 0


async def test_a_private_key_in_a_request_is_left_out(client, forge, github, db):
    await forge.request(text="Use this\n" + PRIVATE)
    assert await collect() == 1
    row = await db.fetchrow("select title, prompt, redacted from prompt_archive")
    assert tuple(row) == (archive.LEFT_OUT, archive.LEFT_OUT, True)


async def test_an_unreadable_pr_is_tried_again_and_does_not_block_others(client, forge, github, db,
                                                                         monkeypatch):
    monkeypatch.setattr(archive, "READ_LIMIT", 1)
    await forge.request(text="one", hours_ago=30)
    await forge.request(text="two", hours_ago=20)
    await collect()
    github.pulls = {101: GitHubError("gh is signed out"), 102: {"commits": 3, "body": pr_body("two", "Did.")}}
    order = [await read_results(NOW + timedelta(minutes=n)) for n in range(3)]
    asked = [path.rsplit("/", 1)[1] for path in github.asked]
    assert sorted(asked[:2]) == ["101", "102"] and asked[2] == "101" and sum(order) == 1
    assert await db.fetchval("select count(*) from prompt_archive where result_pending") == 1
    # After two weeks it is left as it is
    await db.execute("update prompt_archive set created_at = now() - interval '20 days'")
    github.asked.clear()
    assert await read_results() == 0 and github.asked == []
    assert not any(e["result_pending"] for e in (await listed(client))["items"])


async def test_a_run_stops_asking_when_github_keeps_failing(client, forge, github):
    for n in range(5):
        await forge.request(text=f"n{n}")
        github.pulls[101 + n] = GitHubError("down")
    await collect()
    await read_results()
    assert len(github.asked) == archive.FAILURES_IN_A_ROW


async def test_a_404_shows_that_github_answers(client, forge, github):
    for n in range(6):
        await forge.request(text=f"n{n}", hours_ago=30 - n)
        github.pulls[101 + n] = GitHubError("down") if n % 2 else NotFound("no such PR")
    await collect()
    await read_results()
    # The oldest first, so the failures never come three in a row
    assert [path.rsplit("/", 1)[1] for path in github.asked] == [str(101 + n) for n in range(6)]


async def test_a_request_that_lost_its_pr_waits_no_more(client, forge, github, db):
    await forge.request()
    await collect()
    await db.execute("update change_requests set pr_url = null")
    await read_results()
    assert github.asked == [] and (await listed(client))["items"][0]["result_pending"] is False


async def test_a_pr_the_login_cannot_see_yet_is_tried_again(client, forge, github):
    """GitHub answers 404 for a private repo the login has no access to."""
    for n in range(5):
        await forge.request(text=f"n{n}")
    await collect()
    assert await read_results() == 0 and len(github.asked) == 5  # one 404 says nothing of the next
    github.pulls = {101 + n: {"commits": 1, "body": pr_body(f"n{n}", "Did.")} for n in range(5)}
    assert await read_results() == 5


async def test_one_never_tried_is_read_even_after_a_long_stop(client, forge, github, db):
    await forge.request(text="one")
    await collect()
    await db.execute("update prompt_archive set created_at = now() - interval '20 days'")
    github.pulls[101] = {"commits": 1, "body": pr_body("one", "Did.")}
    assert await read_results() == 1


@pytest.mark.parametrize("answer", [None, [], "a page"])
async def test_an_answer_that_is_no_pr_is_asked_for_again(client, forge, github, monkeypatch, answer):
    await forge.request(text="one")
    await collect()

    async def gh_api(path):
        return answer
    with monkeypatch.context() as patched:
        patched.setattr(archive, "gh_api", gh_api)
        assert await read_results() == 0
    assert (await listed(client))["items"][0]["result_pending"] is True
    github.pulls[101] = {"commits": 1, "body": pr_body("one", "Did.")}
    assert await read_results() == 1


@pytest.mark.parametrize("link", [None, f"{REPO}/pull/7/files", f"{REPO}/pull/7"])
async def test_the_requests_own_pr_is_read_whatever_the_link_says(client, forge, github, link):
    await forge.request(text="one")
    await collect()
    [entry] = (await listed(client))["items"]
    res = await client.patch(f"/api/prompts/{entry['id']}", json={"link": link})
    assert res.status_code == 200
    github.pulls[101] = {"commits": 1, "body": pr_body("one", "Did.")}
    assert await read_results() == 1
    whole = (await client.get(f"/api/prompts/{entry['id']}")).json()
    assert (whole["result"], whole["link"]) == ("Did.", link)


async def test_a_request_hidden_on_the_forge_page_is_left_out(client, forge, github, db):
    hidden, _ = await forge.request()
    await db.execute("update change_requests set hidden_at = now() where id = $1", hidden)
    assert await collect() == 0
    await db.execute("update change_requests set hidden_at = null")
    assert await collect() == 1
    [entry] = (await listed(client))["items"]
    await add(client, kind="build", model="claude-x")
    # Hidden after it was archived: gone from the list and the totals until it is shown again
    for hide, found, routed in (("now()", 1, 1), ("null", 2, 2)):
        await db.execute(f"update change_requests set hidden_at = {hide}")
        page = await listed(client)
        assert page["total"] == len(page["items"]) == found
        assert sum(r["kept"] for r in page["routing"]) == routed
        gone = await client.get(f"/api/prompts/{entry['id']}")
        assert gone.status_code == (404 if hide == "now()" else 200)


async def test_a_request_costs_what_all_its_builds_did(client, forge, github):
    """Its own two builds, with another request's build in between."""
    cr, created = await forge.request(text="mine")
    other, _ = await forge.request(text="other", status="failed")
    for request, hour, status, cost in ((cr, 0, "failed", "4"), (other, 1, "failed", "50"),
                                        (cr, 2, "ok", "1")):
        await forge.event("forge.job_started", request, created + timedelta(hours=hour))
        await forge.run(created + timedelta(hours=hour, minutes=30), status, cost=cost)
    await forge.event("forge.pr_opened", cr, created + timedelta(hours=2, minutes=31))
    await collect()
    [entry] = (await listed(client))["items"]
    assert (entry["tries"], entry["cost_usd"], entry["input_tokens"], entry["duration_ms"]) == (
        2, 5.0, 2000, 120000)


async def test_an_unknown_cost_of_one_build_leaves_the_total_unknown(client, forge, github, db):
    await forge.built(tries=2)
    await db.execute("update model_runs set cost_usd = null where status = 'failed'")
    await collect()
    [entry] = (await listed(client))["items"]
    assert (entry["cost_usd"], entry["input_tokens"], entry["model"]) == (None, 2000, "claude-x")


async def test_a_build_cut_off_without_a_row_leaves_the_totals_unknown(client, forge, github, db):
    await forge.built(tries=2)
    await db.execute("delete from model_runs where status = 'failed'")
    await collect()
    [entry] = (await listed(client))["items"]
    assert (entry["cost_usd"], entry["input_tokens"], entry["duration_ms"], entry["tries"],
            entry["model"]) == (None, None, None, 2, "claude-x")


async def test_a_result_typed_in_meanwhile_stays(client, forge, github):
    await forge.request(text="one")
    await collect()
    [entry] = (await listed(client))["items"]
    await client.patch(f"/api/prompts/{entry['id']}", json={"result": "Mine"})
    github.pulls[101] = {"commits": 2, "body": pr_body("one", "Its own")}
    await read_results()
    whole = (await client.get(f"/api/prompts/{entry['id']}")).json()
    assert (whole["result"], whole["pr_commits"], whole["redacted"]) == ("Mine", 2, False)


async def test_a_result_emptied_meanwhile_stays_empty(client, forge, github):
    await forge.request(text="one")
    await collect()
    [entry] = (await listed(client))["items"]
    for result in ("Mine", ""):
        res = await client.patch(f"/api/prompts/{entry['id']}", json={"result": result})
        assert res.status_code == 200
    github.pulls[101] = {"commits": 2, "body": pr_body("one", "password=hunter2hunter2")}
    await read_results()
    whole = (await client.get(f"/api/prompts/{entry['id']}")).json()
    assert (whole["result"], whole["pr_commits"], whole["redacted"]) == (None, 2, False)


async def test_a_deleted_one_loses_its_texts_and_does_not_come_back(client, forge, github, db):
    await forge.request(text="a secret plan")
    await collect()
    [entry] = (await listed(client))["items"]
    assert (await client.delete(f"/api/prompts/{entry['id']}")).status_code == 200
    assert await collect() == 0 and await read_results() == 0 and github.asked == []
    assert (await listed(client))["total"] == 0
    assert (await client.get(f"/api/prompts/{entry['id']}")).status_code == 404
    assert (await client.delete(f"/api/prompts/{entry['id']}")).status_code == 404
    assert tuple(await db.fetchrow("select title, prompt, result from prompt_archive")) == ("", "", None)


async def test_the_job_says_what_it_added(client, forge, github, db):
    await forge.request()
    await archive.run_job()
    await archive.run_job()
    events = await db.fetch("select module, payload from events where kind = 'prompt.collected'")
    assert [(e["module"], json.loads(e["payload"])) for e in events] == [("scribe", {"added": 1})]


async def test_the_command_prints_and_saves_nothing(client, forge, github, db, capsys, monkeypatch):
    from src.db.session import engine

    async def keep_open():  # the tests share the engine
        pass
    monkeypatch.setattr(type(engine), "dispose", lambda self: keep_open())
    await forge.built(text="Add a page")
    await archive._main()
    out = capsys.readouterr().out
    assert "APX-1  Add a page  (claude-x, tries: 1)" in out and "1 merged Forge request" in out
    assert await db.fetchval("select count(*) from prompt_archive") == 0


# ── Scout reports ─────────────────────────────────────────────────

async def report(db, sensitive=False, **more):
    row = {"question": "What is new?", "answer": "This [1].", "provider_used": "grok",
           "model": "grok", "sources": [{"title": "A page", "url": "https://example.com/a"}],
           "fallback_reason": None, **more}
    return await db.fetchval(
        "insert into scout_reports (id, question, answer, provider_used, model, sources, "
        "sensitive, requested_by, latency_ms, fallback_reason) values (gen_random_uuid(), $1, $2, "
        "$3, $4, $5, $6, 'me', 4000, $7) returning id",
        row["question"], row["answer"], row["provider_used"], row["model"],
        json.dumps(row["sources"]), sensitive, row["fallback_reason"])


async def test_keeping_a_scout_report(client, db):
    report_id = await report(db, fallback_reason="grok: off")
    res = (await client.post(f"/api/prompts/scout/{report_id}")).json()
    entry = res["entry"]
    assert res["created"] is True and entry["kind"] == "research" and entry["source"] == "scout"
    assert entry["prompt"] == "What is new?"
    assert entry["result"] == "This [1].\n\nSources:\n[1] A page https://example.com/a"
    assert (entry["model"], entry["provider"], entry["duration_ms"], entry["fallback_reason"]) == (
        "grok", "xai", 4000, "grok: off")
    again = (await client.post(f"/api/prompts/scout/{report_id}")).json()
    assert again["created"] is False and again["entry"]["id"] == entry["id"]
    other = await report(db, question="And now?", fallback_reason=f"grok: refused {GITHUB_KEY}")
    kept = (await client.post(f"/api/prompts/scout/{other}")).json()["entry"]
    assert (kept["fallback_reason"], kept["redacted"]) == ("grok: refused [redacted]", True)
    # Deleted by hand, it can be kept again
    await client.delete(f"/api/prompts/{entry['id']}")
    assert (await client.post(f"/api/prompts/scout/{report_id}")).json()["created"] is True


async def test_a_private_report_is_never_archived(client, db):
    res = await client.post(f"/api/prompts/scout/{await report(db, sensitive=True)}")
    assert res.status_code == 422 and "private" in res.json()["detail"]
    assert (await client.post(f"/api/prompts/scout/{uuid.uuid4()}")).status_code == 404
    assert await db.fetchval("select count(*) from prompt_archive") == 0


# ── By hand ───────────────────────────────────────────────────────

async def test_adding_one_by_hand(client, db):
    await new_project(client)
    entry = await add(client, prompt=f"# Plan a trip\nKey: {GITHUB_KEY}", project="apx",
                      kind="planning", model="claude", tags=[" Trip", "trip", ""], rating=4,
                      link=" https://claude.ai/chat/1 ", note="  ")
    assert entry["title"] == "Plan a trip" and entry["redacted"] is True
    assert GITHUB_KEY not in entry["prompt"] and entry["tags"] == ["trip"] and entry["note"] is None
    assert entry["project"]["key"] == "APX" and entry["link"] == "https://claude.ai/chat/1"
    for table in ("prompt_archive", "events"):
        rows = await db.fetch(f"select * from {table}")
        assert rows and GITHUB_KEY not in str([tuple(row) for row in rows])
    event = await db.fetchrow("select * from events where kind = 'prompt.archived'")
    assert event["module"] == "scribe" and "Plan" not in event["payload"]


async def test_a_key_among_the_tags_is_found_by_its_capitals(client, db):
    key = "AKIA" + "A1B2C3D4" * 2
    entry = await add(client, tags=["Shop", key, "shop"])
    assert entry["tags"] == ["shop", "[redacted]"] and entry["redacted"] is True
    changed = await client.patch(f"/api/prompts/{entry['id']}", json={"tags": [key, "Trip"]})
    assert changed.json()["tags"] == ["[redacted]", "trip"]
    assert key.lower() not in str([tuple(r) for r in await db.fetch("select * from prompt_archive")]).lower()


async def test_a_private_key_saves_nothing(client, db):
    res = await client.post("/api/prompts", json={"prompt": "x", "result": PRIVATE})
    assert res.status_code == 422 and "private key" in res.json()["detail"]
    assert await db.fetchval("select count(*) from prompt_archive") == 0


@pytest.mark.parametrize("body", [
    {}, {"prompt": " "}, {"prompt": None}, {"prompt": "x", "kind": "spaceship"},
    {"prompt": "x", "rating": 6}, {"prompt": "x", "rating": 0}, {"prompt": "x", "project": "ZZZ"},
    {"prompt": "x", "link": "javascript:alert(1)"}, {"prompt": "x", "tags": ["a,b"]},
    {"prompt": "x", "source": "forge"}, {"prompt": "a\x00b"}, {"prompt": "x" * 50_001},
])
async def test_bad_entries_are_refused(client, body):
    assert (await client.post("/api/prompts", json=body)).status_code == 422


async def test_changing_one(client):
    await new_project(client)
    entry = await add(client, rating=2, project="APX", result="Old")
    path = f"/api/prompts/{entry['id']}"
    changed = (await client.patch(path, json={"rating": None, "project": None, "note": "Good"})).json()
    assert (changed["rating"], changed["project"], changed["note"], changed["result"]) == (
        None, None, "Good", "Old")
    for body in ({"title": " "}, {"prompt": None}, {"kind": None}, {"tags": None}, {"used_count": 3},
                 {"result": PRIVATE}):
        assert (await client.patch(path, json=body)).status_code == 422, body
    assert (await client.patch(f"/api/prompts/{uuid.uuid4()}", json={})).status_code == 404


async def test_texts_at_their_limit_are_kept_whole(client):
    sent = {"prompt": "p" * 50_000, "title": "t" * 120, "link": "https://example.com/" + "a" * 480,
            "tags": ["g" * 40], "model": "m" * 100}
    entry = await add(client, **sent)
    assert {name: entry[name] for name in sent} == sent and entry["redacted"] is False


async def test_writing_over_the_redacted_part_makes_it_whole(client):
    entry = await add(client, prompt=f"Use {GITHUB_KEY}", title="A key")
    path = f"/api/prompts/{entry['id']}"
    assert (await client.patch(path, json={"rating": 5})).json()["redacted"] is True
    assert (await client.patch(path, json={"prompt": "Use the key"})).json()["redacted"] is False
    # The word itself, typed by hand, is nothing taken out
    assert (await client.patch(path, json={"note": "Shows [redacted]"})).json()["redacted"] is False
    assert (await client.patch(path, json={"result": GITHUB_KEY})).json()["redacted"] is True


async def test_using_one_counts(client):
    entry = await add(client)
    assert entry["used_count"] == 0 and entry["last_used_at"] is None
    await client.post(f"/api/prompts/{entry['id']}/used")
    used = (await client.post(f"/api/prompts/{entry['id']}/used")).json()
    assert used["used_count"] == 2 and used["last_used_at"]


async def test_a_login_is_needed(anon):
    assert (await anon.get("/api/prompts")).status_code == 401


# ── Finding them again ────────────────────────────────────────────

async def test_search_and_filters(client):
    await new_project(client)
    one = await add(client, prompt="Review the DIFF for races", kind="review", project="APX")
    two = await add(client, prompt="Name the shop", result="100% Steel", kind="writing", tags=["shop"])
    ids = lambda body: [e["id"] for e in body["items"]]
    assert ids(await listed(client)) == [two["id"], one["id"]]
    assert ids(await listed(client, q="diff races")) == [one["id"]]
    assert ids(await listed(client, q="races shop")) == []
    assert ids(await listed(client, q="100%")) == [two["id"]]
    assert ids(await listed(client, q="%")) == [two["id"]]  # the sign itself, not "anything"
    assert ids(await listed(client, kind="review")) == [one["id"]]
    assert ids(await listed(client, project="apx")) == [one["id"]]
    assert ids(await listed(client, source="forge")) == []
    page = await listed(client, limit=1, offset=1)
    assert ids(page) == [one["id"]] and page["total"] == 2


async def test_best_first(client):
    plain, used, top = [await add(client, prompt=p) for p in ("plain", "used", "top")]
    await client.post(f"/api/prompts/{used['id']}/used")
    await client.patch(f"/api/prompts/{top['id']}", json={"rating": 5})
    titles = [e["title"] for e in (await listed(client, best=True))["items"]]
    assert titles == ["top", "used", "plain"]


async def test_the_list_cuts_long_texts(client):
    await add(client, prompt="word " * 2000)
    [entry] = (await listed(client))["items"]
    assert len(entry["prompt_preview"]) <= 280 and "prompt" not in entry


async def test_which_model_did_what(client, forge, github):
    for n, (model, cost, commits, tries) in enumerate([
            ("claude-x", "1.00", 1, 1), ("claude-x", "3.00", 4, 1), ("claude-x", "8.00", 1, 2),
            ("nemotron", "0", 1, 1)], 1):
        await forge.built(tries=tries, model=model, cost=cost, text=f"n{n}", hours_ago=20 * n)
        github.pulls[100 + n] = {"commits": commits, "body": None}
    await collect()
    await read_results()
    await add(client, kind="writing", model="claude-x", rating=4)
    await add(client, kind="writing", model="claude-x", rating=5)
    await add(client, kind="writing")  # no model named: not counted
    routing = (await listed(client, q="nothing like this"))["routing"]
    assert [(r["kind"], r["model"], r["kept"], r["builds"], r["first_time"], r["rating"],
             r["cost_usd"], r["on_a_plan"]) for r in routing] == [
        ("build", "claude-x", 3, 3, 1, None, 3.0, True),
        ("build", "nemotron", 1, 1, 1, None, 0.0, True),
        ("writing", "claude-x", 2, 0, 0, 4.5, None, False)]


def test_the_worker_still_writes_the_headings_read_here():
    import inspect

    from src.forge_worker.worker import Worker
    source = inspect.getsource(Worker.publish)
    assert r"## The request\n\n{job.text}\n\n" in source
    assert r"## What {job.builder} did\n\n{run.summary or '(no summary)'}\n\n" in source
    assert r"## Files committed by the worker\n\n" in source
