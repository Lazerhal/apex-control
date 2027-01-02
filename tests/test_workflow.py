"""The Workflow page's data (src/workflow.py): where every job is, whose turn it is, and what is said about a
merged one."""
import json
import os
import subprocess
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from src import first_build, idea_build, scaffold, workflow
from src.db.models import ChangeRequest, Project
from tests.test_approvals import told  # noqa: F401 (fixture)
from tests.test_austin_build_weekly import FakeModel, idea, ref, sessions  # noqa: F401 (fixture)
from tests.test_idea_gates import approve, on_github, start  # noqa: F401 (fixture)
from tests.test_scaffold import confirm, places, ready  # noqa: F401 (fixtures)

APEX = "https://github.com/Lazerhal/apex-control"


async def board(client):
    res = await client.get("/api/workflow")
    assert res.status_code == 200, res.text
    return res.json()


async def only(client, *names):
    """The one job there is: its stage and state, or the named parts."""
    (job,) = (await board(client))["jobs"]
    return tuple(job[name] for name in names or ("stage", "state"))


@pytest.fixture
async def shop(client):
    res = await client.post("/api/projects", json={"name": "Shop", "type": "saas", "key": "SHP"})
    assert res.status_code == 201, res.text
    return uuid.UUID(res.json()["id"])


@pytest.fixture(autouse=True)
def nothing_kept():
    workflow._kept.clear()


async def ask(client, db, project="SHP", text="Widen the button", **values):
    """A change request with these columns set."""
    res = await client.post("/api/change-requests", json={"project": project, "text": text})
    assert res.status_code == 201, res.text
    for name, value in values.items():
        await db.execute(f"update change_requests set {name} = $1 where key = $2", value, res.json()["key"])
    return res.json()["key"]


def pr(number):
    return {"pr_number": number, "pr_url": f"https://github.com/Lazerhal/shop/pull/{number}"}


async def pulls(db, project, *found, repo="Lazerhal/shop", minutes=5, error=None):
    await db.execute("update projects set github_repo = $2 where id = $1", project, f"https://github.com/{repo}")
    at = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    await db.execute("delete from repo_activity")
    await db.execute("insert into repo_activity (id, project_id, repo, checked_at, ok_at, error, open_prs) values "
                     "(gen_random_uuid(), $1, $2, $3, $3, $4, $5)", project, repo, at, error, json.dumps(
                         [{"number": n, "title": "x", "draft": False, "ci": ci} for n, ci in found]))
    await db.execute("update repo_activity set open_pr_count = $1", len(found))


async def host(db, project, live=None, status="SUCCESS", name="web", minutes=5, latest=None):
    at = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    facts = [{"label": label, "value": value, "at": at.isoformat()}
             for label, value in (("Live", live), ("Latest", latest)) if value]
    await db.execute("insert into service_reads (id, project_id, source, target, name, health, status, checked_at, "
                     "ok_at, facts) values (gen_random_uuid(), $1, 'railway', $2, $2, 'good', $3, $4, $4, $5)",
                     project, name, status, at, json.dumps(facts))


def hours_ago(hours):
    return datetime.now(timezone.utc) - timedelta(hours=hours)


def git(folder, *args, at=None):
    return subprocess.run(["git", "-c", "user.name=x", "-c", "user.email=x@example.com", "-C", str(folder), *args],
                          check=True, capture_output=True, text=True,
                          # Without GIT_DIR and the like, which a git hook that runs these tests would pass on
                          env={**{name: value for name, value in os.environ.items() if not name.startswith("GIT_")},
                               **({"GIT_COMMITTER_DATE": at} if at else {})}).stdout.strip()


def commits(folder, *subjects):
    """A repo that began long ago, with these commits since. Returns their short hashes."""
    if not folder.exists():
        folder.mkdir()
        git(folder, "init", "-q")
        git(folder, "commit", "-q", "--allow-empty", "-m", "Start", at="2026-01-01T00:00:00Z")
    found = []
    for subject in subjects:
        git(folder, "commit", "-q", "--allow-empty", "-m", subject)
        found.append(git(folder, "rev-parse", "--short=7", "HEAD"))
    return found


# ── An idea, all the way ──────────────────────────────────────────

async def test_an_idea_goes_through_every_stage_as_one_job(client, db, idea, told, places):
    assert await only(client) == ("idea", "yours")
    key = (await client.post(f"/api/ideas/{idea['id']}/build")).json()["key"]
    assert await only(client, "stage", "state", "request", "ref") == ("spec", "approval", key, ref(idea["id"]))
    await approve(client, key)
    assert await only(client, "stage", "state", "request") == ("spec", "moving", None)
    await idea_build.draft_specs(sessions(), FakeModel())
    assert await only(client, "stage", "state", "request") == ("approval", "approval", None)  # he reads the spec
    res = await client.post(f"/api/ideas/{idea['id']}/spec/approve", json={"version": 1})
    assert res.status_code == 200, res.text
    assert await only(client) == ("approval", "yours")  # the next one is his to ask for

    res = await client.post(f"/api/ideas/{idea['id']}/repo", json={})
    assert res.status_code == 201, res.text
    key = res.json()["key"]
    assert await only(client, "stage", "state", "request") == ("approval", "approval", key)
    await confirm(client, key)
    assert await only(client) == ("approval", "moving")
    await scaffold.run_job(sessions())
    assert await only(client) == ("approval", "yours")
    await db.execute("update projects set github_repo = 'https://github.com/Lazerhal/quote-tracker'")
    key = await start(client, idea)
    assert await only(client, "stage", "state", "request") == ("approval", "approval", key)
    await approve(client, key)
    await first_build.run_job(sessions())

    # From here on it is a change request, and still one job with the idea's title
    job = ("QUT-1", "Quote tracker", "idea", "QUT", f"idea:{idea['id']}")
    assert await only(client) == ("build", "waiting")
    assert await only(client, "ref", "title", "kind", "project", "id") == job
    await db.execute("update change_requests set status = 'building'")
    assert await only(client) == ("build", "moving")
    await db.execute("update change_requests set status = 'review', pr_number = 1, "
                     "pr_url = 'https://github.com/Lazerhal/quote-tracker/pull/1'")
    assert await only(client) == ("review", "approval")
    await db.execute("update change_requests set status = 'merged', finished_at = now()")
    assert await only(client) == ("live", "merged")
    assert await only(client, "ref", "title", "kind", "project", "id") == job
    await db.execute("update change_requests set finished_at = now() - interval '15 days'")
    assert (await board(client))["jobs"] == []


async def test_a_first_build_that_came_to_nothing_is_still_one_job(client, db, on_github, told):
    await approve(client, await start(client, on_github))
    await first_build.run_job(sessions())
    await db.execute("update change_requests set status = 'failed', finished_at = now(), error = 'tests failed'")
    assert await only(client, "stage", "state", "now") == (
        "build", "trouble", "The first build, QUT-1, came to nothing (failed).")
    key = await start(client, on_github)
    assert await only(client, "stage", "state", "request") == ("approval", "approval", key)
    await approve(client, key)
    assert await only(client) == ("approval", "moving")
    await first_build.run_job(sessions())
    assert await only(client, "ref", "stage", "state") == ("QUT-2", "build", "waiting")  # not the lost one too
    await db.execute("update change_requests set status = 'merged', finished_at = now() where key = 'QUT-2'")
    await ask(client, db, project="QUT", status="failed")  # after it: a job of its own
    assert sorted(job["ref"] for job in (await board(client))["jobs"]) == ["QUT-2", "QUT-3"]


async def test_a_paused_project_keeps_its_first_build_as_one_job(client, db, on_github, told):
    for status in ("failed", "review"):
        await approve(client, await start(client, on_github))
        await first_build.run_job(sessions())
        await db.execute("update change_requests set status = $1, finished_at = now() where status = 'queued'", status)
    await db.execute("update projects set stage = 'paused'")
    assert await only(client, "ref", "title", "stage") == ("QUT-2", "Quote tracker", "review")


async def test_another_request_that_is_merged_first_is_not_the_ideas(client, db, on_github, told):
    await approve(client, await start(client, on_github))
    await first_build.run_job(sessions())
    await db.execute("update change_requests set status = 'review'")
    await ask(client, db, project="QUT", text="Fix a typo", status="merged")
    assert sorted((job["ref"], job["title"], job["stage"]) for job in (await board(client))["jobs"]) == [
        ("QUT-1", "Quote tracker", "review"), ("QUT-2", "Fix a typo", "live")]
    # Where no approval says which one it was, it goes by what the Ideas page says
    await db.execute("update approval_requests set proposed_action = proposed_action - 'change_request'")
    assert ("QUT-2", "Quote tracker") in [(job["ref"], job["title"]) for job in (await board(client))["jobs"]]


async def test_a_first_build_that_failed_is_gone_with_its_project(client, db, on_github, told):
    await approve(client, await start(client, on_github))
    await first_build.run_job(sessions())
    await db.execute("update change_requests set status = 'failed', finished_at = now(), error = 'tests failed'")
    for stage in ("paused", "retired"):
        await db.execute("update projects set stage = $1", stage)
        assert (await board(client))["jobs"] == [], stage


@pytest.mark.parametrize("change", ["status = 'cancelled'", "hidden_at = now()",
                                    "finished_at = now() - interval '15 days'"])
async def test_a_first_build_he_is_done_with_needs_no_look(client, db, on_github, told, change):
    await approve(client, await start(client, on_github))
    await first_build.run_job(sessions())
    await db.execute("update change_requests set status = 'failed', finished_at = now()")
    await db.execute(f"update change_requests set {change}")
    assert await only(client) == ("approval", "yours")


async def test_a_first_build_queued_while_it_looks_is_there(client, db, on_github, told, monkeypatch):
    await approve(client, await start(client, on_github))
    standings = workflow.idea_gates.standings

    async def queued_first(db, ideas):
        await first_build.run_job(sessions())
        return await standings(db, ideas)
    monkeypatch.setattr(workflow.idea_gates, "standings", queued_first)
    assert await only(client, "ref", "stage") == ("QUT-1", "build")


async def test_ideas_set_aside_are_in_no_stage(client, idea):
    for to, backlog in (("backlog", 1), ("drop", 0)):
        await client.post(f"/api/idea-gates/{idea['id']}/move", json={"to": to})
        now = await board(client)
        assert (now["jobs"], now["backlog"]) == ([], backlog)


async def test_what_he_approved_waits_while_apex_is_paused_or_the_card_is_held(client, db, idea, told):
    await approve(client, (await client.post(f"/api/ideas/{idea['id']}/build")).json()["key"])
    await client.post("/api/control/pause", json={})
    assert await only(client) == ("spec", "waiting")
    assert (await board(client))["paused"] is True
    await client.post("/api/control/resume", json={})
    assert await only(client) == ("spec", "moving")
    await client.put("/api/gpu/holds/manual", json={"level": "in_use", "minutes": 30})
    assert await only(client) == ("spec", "waiting")


# ── A change request ──────────────────────────────────────────────

@pytest.mark.parametrize("values, stage, state, said", [
    ({}, "build", "waiting", "Waits for Forge."),
    ({"status": "planning"}, "build", "waiting", "Is being planned."),
    ({"status": "building", "model": "grok"}, "build", "moving", "Forge builds it with Grok."),
    ({"status": "failed", "error": "npm test\nfailed"}, "build", "trouble", "Failed: npm test failed"),
    ({"status": "failed", **pr(3)}, "review", "trouble", "Failed."),
    ({"status": "review", **pr(3)}, "review", "approval", "Its pull request waits for you."),
    ({"status": "approved", **pr(3)}, "review", "approval",
     "You approved it. Its pull request waits for your merge."),
])
async def test_where_a_change_request_is(client, db, shop, values, stage, state, said):
    key = await ask(client, db, **values)
    assert await only(client, "ref", "title", "kind", "project", "stage", "state", "now") == (
        key, "Widen the button", "request", "SHP", stage, state, said)


@pytest.mark.parametrize("checks, state, said", [
    ("success", "approval", "Its pull request passed GitHub’s checks and waits for you."),
    ("failure", "trouble", "GitHub’s checks failed on its pull request."),
    ("pending", "waiting", "GitHub’s checks still ran on its pull request when APEX last looked."),
    ("unknown", "approval", "Its pull request waits for you."),
    ("partial", "approval", "Its pull request waits for you. Only some of GitHub’s checks were read."),
])
async def test_what_githubs_checks_say(client, db, shop, checks, state, said):
    await ask(client, db, status="review", **pr(3))
    await pulls(db, shop, (2, "failure"), (3, checks))
    assert await only(client, "state", "now") == (state, said)


@pytest.mark.parametrize("checks, state, said", [
    ("failure", "trouble", "GitHub’s checks failed on its pull request. APEX has that from an earlier look."),
    ("success", "approval",
     "Its pull request passed GitHub’s checks and waits for you. APEX has that from an earlier look."),
    ("unknown", "approval", "Its pull request waits for you."),
])
async def test_checks_kept_from_an_earlier_look_say_so(client, db, shop, checks, state, said):
    await ask(client, db, status="review", **pr(3))
    await pulls(db, shop, (3, checks))
    await db.execute("""update repo_activity set open_prs = jsonb_set(open_prs, '{0,ci_carried}', 'true')""")
    assert await only(client, "state", "now") == (state, said)


@pytest.mark.parametrize("old", [{"minutes": 60 * 24}, {"error": "no answer"}])
async def test_checks_read_long_ago_are_not_repeated(client, db, shop, old):
    await ask(client, db, status="review", **pr(3))
    await pulls(db, shop, (3, "failure"), **old)
    assert await only(client, "state", "now") == ("approval", "Its pull request waits for you.")


async def test_a_pull_request_that_is_not_open_any_more(client, db, shop):
    """Merged or closed on GitHub while the Forge worker is off."""
    await ask(client, db, status="review", updated_at=hours_ago(1), **pr(3))
    await pulls(db, shop, (2, "success"))
    assert await only(client, "state") == ("waiting",)
    for change in ("open_pr_count = 2", "open_pr_count = 1, open_prs_capped = true",
                   "open_prs_capped = false, ok_at = now() - interval '80 minutes'"):  # not the whole list, or older
        await db.execute(f"update repo_activity set {change}")
        assert await only(client, "state") == ("approval",)


async def test_what_is_over_hidden_or_parked_is_not_there(client, db, shop):
    for over in ("rejected", "cancelled"):
        await ask(client, db, status=over)
    long_ago = datetime.now(timezone.utc) - timedelta(days=workflow.DAYS, hours=1)
    await ask(client, db, status="merged", finished_at=long_ago)
    await ask(client, db, status="failed", finished_at=long_ago)
    await ask(client, db, status="merged", hidden_at=datetime.now(timezone.utc))
    assert (await board(client))["jobs"] == []
    await ask(client, db, status="review", updated_at=long_ago)  # not over, however old
    assert len((await board(client))["jobs"]) == 1
    await db.execute("update projects set stage = 'parked'")
    assert (await board(client))["jobs"] == []


async def test_the_limit_never_hides_one_under_way(client, db, shop, monkeypatch):
    monkeypatch.setattr(workflow, "MAX_REQUESTS", 2)
    await ask(client, db, text="Mine", status="review")
    for status in ("merged", "failed"):
        await ask(client, db, text=status, status=status, hidden_at=datetime.now(timezone.utc))
    await ask(client, db, text="Older", status="merged")
    for text in ("Newer", "Newest"):
        assert [job["title"] for job in (await board(client))["jobs"]][0] == "Mine"
        await ask(client, db, text=text, status="merged")
    now = await board(client)
    assert ([job["title"] for job in now["jobs"]], now["cut"]) == (["Mine", "Newest"], True)
    monkeypatch.setattr(workflow, "MAX_REQUESTS", 4)
    now = await board(client)
    assert ([job["title"] for job in now["jobs"]], now["cut"]) == (["Mine", "Newest", "Newer", "Older"], False)


async def test_his_turn_comes_first_then_what_went_wrong(client, db, shop):
    for status in ("merged", "queued", "building", "failed", "review"):
        await ask(client, db, text=status, status=status)
    assert [job["title"] for job in (await board(client))["jobs"]] == ["review", "failed", "building", "queued", "merged"]


async def test_other_approvals_are_counted_once(client, db, idea, shop):
    async def file(**more):
        res = await client.post("/api/approvals", json={"type": "newsletter.send", "title": "x", "description": "x",
                                                        "requested_by": "x", **more})
        assert res.status_code == 201, res.text
        return res.json()["key"]
    await client.post(f"/api/ideas/{idea['id']}/build")  # on its own card
    assert (await board(client))["other_approvals"] == 0
    await file()
    await client.post(f"/api/approvals/{await file()}/reject", json={})
    await db.execute("update approval_requests set expires_at = now() - interval '1 minute' where title = $1 and "
                     "number = $2", "x", int((await file())[2:]))
    assert (await board(client))["other_approvals"] == 1


# ── Whether a merged one runs ─────────────────────────────────────

@pytest.mark.parametrize("subject, number", [
    ("Merge pull request #146 from Lazerhal/forge/APX-3", 146), ("Widen the button (#7)", 7),
    ("Widen the button (#7) again", None), ("Fix #7", None), ("", None)])
def test_the_pull_request_of_a_commit(subject, number):
    assert workflow.pull_number(subject) == number


@pytest.mark.parametrize("subject, found", [
    ("Merge pull request #14 from x/revert-12-widen", (12, True)), ('Revert "Widen (#12)" (#14)', (12, True)),
    ('Revert "Merge pull request #12 from x/y"', (12, True)), ('Reapply "Widen (#12)" (#15)', (12, False)),
    ('Revert "Revert "Widen (#12)" (#14)" (#15)', (14, True)), ('Revert "Revert "Widen (#12)""', (12, False)),
    ('Reapply "Revert "Widen (#12)""', (12, True)), ('Revert "Reapply "Widen (#12)""', (12, True)),
    ('Revert "Revert "Revert "Widen (#12)"""', (12, True)), ('Revert "Widen"', None), ("Widen (#12)", None)])
def test_what_a_commit_takes_back(subject, found):
    assert workflow.undone(subject) == found


async def test_apex_itself_is_live_once_its_folder_has_the_change(client, db, shop, tmp_path, monkeypatch):
    monkeypatch.setattr(workflow, "ROOT", tmp_path / "live")
    await db.execute("update projects set key = 'APX', github_repo = $1", APEX)
    await ask(client, db, project="APX", status="merged", **pr(12))
    assert await only(client, "state", "now") == ("merged", "Merged. APEX can’t tell whether it is deployed.")
    commits(tmp_path / "live", "Merge pull request #11 from x/y")
    assert await only(client, "state", "now") == ("yours", "Merged, not deployed yet. “deploy APX” puts it live.")
    commits(tmp_path / "live", "Merge pull request #12 from x/y")
    assert await only(client, "state", "now") == ("live", "Live: it is in the version that runs on this PC.")
    # A deploy under way: what it brings isn't live yet, what was there before still is
    note, live = tmp_path / "live" / ".git" / "apex-deploy-unfinished", tmp_path / "live"
    old, new = git(live, "rev-parse", "HEAD~1"), git(live, "rev-parse", "HEAD")
    for versions, state in ((f"{old} {old} {new}", "waiting"), (f"{old} {new} {new}", "waiting"),
                            (f"{new} {new} {new}", "live"), (f"unknown {old} {new}", "waiting"),
                            (f"unknown {new} {new}", "merged"), ("damaged", "merged"), ("", "merged"),
                            (old, "waiting"), (new, "live")):  # the last two as an older apex-deploy notes them
        note.write_text(versions + "\n")
        assert await only(client, "state") == (state,), versions
    note.unlink()
    # No deploy under way: what the last one left runs, also when more was pulled by hand
    done = live / ".git" / "apex-deploy-done"
    for version, state in ((new, "live"), (old, "yours"), ("damaged", "merged")):
        done.write_text(version + "\n")
        assert await only(client, "state") == (state,), version
    done.write_text(new + "\n")
    # Git that doesn't say whether one is under way is no deploy under way
    async def half(folder, *arguments, timeout):
        if "--git-path" in arguments:
            raise workflow.GitFailed("no answer in time")
        return await real(folder, *arguments, timeout=timeout)
    real = workflow.git
    monkeypatch.setattr(workflow, "git", half)
    assert await only(client, "state", "now") == ("merged", "Merged. APEX can’t tell whether it is deployed.")


async def test_a_project_with_no_record_of_its_deploys(client, db, shop):
    await ask(client, db, status="merged", **pr(12))
    assert await only(client, "state", "now") == ("merged", "Merged. APEX has no record of this project’s deploys.")


async def test_the_commit_a_service_runs_says_whether_it_is_live(client, db, shop, tmp_path):
    first, _, third = commits(tmp_path / "shop", "Merge pull request #11 from x/y", "Widen (#12)", "Later (#13)")
    await ask(client, db, status="merged", **pr(12))
    unsure = ("merged", "Merged. APEX can’t tell whether the version that runs has it.")
    await host(db, shop)
    assert await only(client, "state", "now") == unsure
    for live, said in (
        (f"SUCCESS {third} Later (#13)", unsure),  # no folder to look it up in
        ("SUCCESS 0123456 Widen (#12)", ("live", "Live: Railway runs it.")),  # the message names it
        ("SUCCESS", unsure),
    ):
        await db.execute("delete from service_reads")
        await host(db, shop, live)
        assert await only(client, "state", "now") == said
    await db.execute("update projects set local_path = $1", str(tmp_path / "shop"))
    for live, status, said in (
        (f"SUCCESS {third} Later (#13)", "SUCCESS", ("live", "Live: Railway runs it.")),
        (f"SUCCESS {first} Merge pull request #11 from x/y", "SUCCESS",
         ("waiting", "Merged. Railway ran an older version when APEX last looked.")),
        (f"SUCCESS {third} Later (#13)", "FAILED", ("live", "Live: Railway runs it.")),  # a later change's
        ("SUCCESS 0123456 Not in the folder", "SUCCESS", unsure),
    ):
        await db.execute("delete from service_reads")
        await host(db, shop, live, status)
        assert await only(client, "state", "now") == said


async def test_a_deploy_that_failed_counts_only_if_it_had_the_change(client, db, shop, tmp_path):
    first, second, third = commits(tmp_path / "shop", "Merge pull request #11 from x/y", "Widen (#12)", "Later (#13)")
    await db.execute("update projects set local_path = $1", str(tmp_path / "shop"))
    await ask(client, db, status="merged", **pr(12))
    failed = ("trouble", "Merged, and the newest deploy of Railway failed.")
    for live, latest, said in (
        (f"SUCCESS {first} x", f"FAILED {second} Widen (#12)", failed),
        (f"SUCCESS {first} x", f"FAILED {third} Later (#13)", failed),
        (None, f"CRASHED {third} Later (#13)", failed),
        (f"SUCCESS {first} x", f"FAILED {first} x",  # from before the merge
         ("waiting", "Merged. Railway ran an older version when APEX last looked.")),
        (f"SUCCESS {second} Widen (#12)", f"FAILED {third} Later (#13)", ("live", "Live: Railway runs it.")),
        ("SUCCESS 0123456 x", "FAILED 1234567 Another (#14)",  # neither is in the folder
         ("merged", "Merged. APEX can’t tell whether the version that runs has it.")),
    ):
        await db.execute("delete from service_reads")
        await host(db, shop, live, latest.split()[0], latest=latest)
        assert await only(client, "state", "now") == said, latest


async def test_a_project_with_two_services(client, db, shop, tmp_path):
    first, second = commits(tmp_path / "shop", "Merge pull request #11 from x/y", "Widen (#12)")
    old, new = f"SUCCESS {first} x", f"SUCCESS {second} Widen (#12)"
    await db.execute("update projects set local_path = $1", str(tmp_path / "shop"))
    await ask(client, db, status="merged", **pr(12))
    await host(db, shop, new, name="worker")
    await host(db, shop, old, name="web", latest=f"FAILED {second} Widen (#12)")
    assert await only(client, "state", "now") == (
        "live", "Live: worker on Railway runs it. web on Railway ran an older version when APEX last looked.")
    await db.execute("update service_reads set status = 'FAILED' where name = 'web'")
    assert await only(client, "state", "now") == ("trouble", "Merged, and the newest deploy of web on Railway failed.")
    # Taken back, and one of the two still runs the version that has it
    gone, = commits(tmp_path / "shop", 'Revert "Widen (#12)" (#13)')
    await db.execute("delete from service_reads")
    await host(db, shop, new, name="worker")
    await host(db, shop, f"SUCCESS {gone} x", name="web")
    assert await only(client, "state", "now") == (
        "live", "Live: worker on Railway runs it. web on Railway ran one it was taken out of.")
    await db.execute("delete from service_reads where name = 'worker'")
    assert await only(client, "state", "now") == ("merged", "Merged, and reverted since.")


async def test_a_service_read_long_ago_is_not_called_older(client, db, shop, tmp_path):
    first, _ = commits(tmp_path / "shop", "Merge pull request #11 from x/y", "Widen (#12)")
    await db.execute("update projects set local_path = $1", str(tmp_path / "shop"))
    await ask(client, db, status="merged", **pr(12))
    await host(db, shop, f"SUCCESS {first} x", minutes=60 * 24)
    assert await only(client, "state") == ("merged",)


async def test_a_service_read_long_ago_is_not_called_live(client, db, shop):
    await ask(client, db, status="merged", **pr(12))
    await host(db, shop, "SUCCESS 0123456 Widen (#12)")
    assert await only(client, "state") == ("live",)
    once = ("merged", "Merged. Railway ran it, but APEX couldn’t look again lately.")
    await db.execute("update service_reads set error = 'HTTP 500'")  # a failed read keeps what the last good one said
    assert await only(client, "state", "now") == once
    await db.execute("delete from service_reads")
    await host(db, shop, "SUCCESS 0123456 Widen (#12)", minutes=60 * 24)
    assert await only(client, "state", "now") == once


async def test_a_service_read_long_ago_is_not_called_reverted(client, db, shop, tmp_path):
    _, gone = commits(tmp_path / "shop", "Widen (#12)", 'Revert "Widen (#12)" (#13)')
    await db.execute("update projects set local_path = $1", str(tmp_path / "shop"))
    await ask(client, db, status="merged", **pr(12))
    await host(db, shop, f"SUCCESS {gone} x")
    assert await only(client, "now") == ("Merged, and reverted since.",)
    await db.execute("update service_reads set error = 'HTTP 500'")
    assert await only(client, "state", "now") == (
        "merged", "Merged. Railway ran a version it was taken out of, but APEX couldn’t look again lately.")


@pytest.mark.parametrize("path", [".", "~nobody-by-this-name/shop", "/" + "x" * 400, "/nowhere/shop"])
async def test_a_folder_that_is_none_spoils_nothing(client, db, shop, path):
    await db.execute("update projects set local_path = $1", path)
    await ask(client, db, status="merged", **pr(12))
    await host(db, shop, "SUCCESS 0123456 Later (#13)")
    assert await only(client, "state", "now") == (
        "merged", "Merged. APEX can’t tell whether the version that runs has it.")


async def looked_up(folder, number, commit="HEAD", asked=None):
    workflow._kept.clear()
    cr = ChangeRequest(pr_number=number, created_at=asked or hours_ago(1))
    return await workflow._look_up(workflow.Repos(), folder, commit, cr, Project(primary_branch="main"))


async def test_one_that_is_missing_may_be_there_where_not_every_merge_has_its_number(tmp_path):
    folder = tmp_path / "shop"
    live, _ = commits(folder, "Widen the button", "Later (#13)")
    assert await looked_up(folder, 13) == "in"
    assert await looked_up(folder, 12) is None  # it could be "Widen the button"
    assert await looked_up(folder, 12, asked=datetime.now(timezone.utc) + timedelta(minutes=1)) == "out"  # no, later
    assert await looked_up(tmp_path / "nowhere", 12) is None
    # Until main is seen to have got it later
    git(folder, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert await looked_up(folder, 13, live) == "out"


async def test_one_from_before_what_was_read_may_be_there(tmp_path, monkeypatch):
    folder = tmp_path / "shop"
    commits(folder, "Widen (#12)", "Later (#13)", "Last (#14)")
    monkeypatch.setattr(workflow, "MAX_LOG", 2)
    assert await looked_up(folder, 12) is None  # it is there, but further back
    monkeypatch.setattr(workflow, "MAX_LOG", 4)
    assert (await looked_up(folder, 12), await looked_up(folder, 11)) == ("in", "out")
    # Nor does an old origin/main that has it say that this version hasn't
    git(folder, "update-ref", "refs/remotes/origin/main", "HEAD~2")
    monkeypatch.setattr(workflow, "MAX_LOG", 2)
    assert await looked_up(folder, 12) is None


async def test_a_change_that_came_in_through_another_branch_is_there(tmp_path):
    folder = tmp_path / "shop"
    commits(folder, "Merge pull request #10 from x/y")
    start = git(folder, "rev-parse", "HEAD")
    commits(folder, "Merge pull request #12 from x/y")
    theirs = git(folder, "rev-parse", "HEAD")
    git(folder, "reset", "-q", "--hard", start)
    commits(folder, "Typed straight into main")
    git(folder, "merge", "-q", "-m", "Merge branch 'main' of github.com", theirs)
    assert await looked_up(folder, 12) == "in"


@pytest.mark.parametrize("revert, again", [
    ("Merge pull request #14 from x/revert-12-widen", "Merge pull request #15 from x/revert-14-revert-12-widen"),
    ('Revert "Widen (#12)" (#14)', 'Revert "Revert "Widen (#12)" (#14)" (#15)'),
])
async def test_a_change_that_was_taken_back_is_not_live(client, db, shop, tmp_path, monkeypatch, revert, again):
    folder = tmp_path / "live"
    commits(folder, "Widen (#12)", revert)
    assert (await looked_up(folder, 12), await looked_up(folder, 14)) == ("reverted", "in")
    monkeypatch.setattr(workflow, "ROOT", folder)
    await db.execute("update projects set key = 'APX', github_repo = $1", APEX)
    await ask(client, db, project="APX", status="merged", **pr(12))
    assert await only(client, "state", "now") == ("merged", "Merged, and reverted since.")
    commits(folder, again)
    assert (await looked_up(folder, 12), await looked_up(folder, 14)) == ("in", "reverted")
    commits(folder, "Merge pull request #16 from x/revert-15-again")  # and taken back once more
    assert (await looked_up(folder, 12), await looked_up(folder, 14)) == ("reverted", "in")


async def test_a_revert_inside_a_pull_request_goes_by_that_one(tmp_path):
    folder = tmp_path / "shop"
    commits(folder, "Widen (#12)")
    git(folder, "checkout", "-q", "-b", "back")
    commits(folder, 'Revert "Widen (#12)"')
    git(folder, "checkout", "-q", "-")
    git(folder, "merge", "-q", "--no-ff", "-m", "Merge pull request #14 from x/revert-12-widen", "back")
    assert await looked_up(folder, 12) == "reverted"
    commits(folder, "Merge pull request #15 from x/revert-14-back")
    assert await looked_up(folder, 12) == "in"
    commits(folder, 'Revert "Widen (#12)"')  # straight on main
    assert await looked_up(folder, 12) == "reverted"
    # Put back on a branch whose name says nothing
    git(folder, "checkout", "-q", "-b", "again")
    commits(folder, 'Reapply "Widen (#12)"')
    git(folder, "checkout", "-q", "-")
    git(folder, "merge", "-q", "--no-ff", "-m", "Merge pull request #16 from x/again", "again")
    assert await looked_up(folder, 12) == "in"
    commits(folder, 'Revert "Merge pull request #16 from x/again"')
    assert await looked_up(folder, 12) == "reverted"


async def test_a_change_that_was_put_back_is_live_again(tmp_path):
    folder = tmp_path / "shop"
    commits(folder, "Widen (#12)", 'Revert "Widen (#12)" (#14)', 'Reapply "Widen (#12)" (#15)')
    assert await looked_up(folder, 12) == "in"
    commits(folder, 'Revert "Reapply "Widen (#12)" (#15)" (#16)')
    assert await looked_up(folder, 12) == "reverted"


async def test_a_version_is_read_once_and_a_new_one_at_once(tmp_path, monkeypatch):
    folder = tmp_path / "shop"
    commits(folder, "Widen (#12)")
    asked = []

    async def watched(folder, *arguments, **options):
        asked.append(arguments[0])
        return await real(folder, *arguments, **options)
    real = workflow.git
    monkeypatch.setattr(workflow, "git", watched)
    repos = workflow.Repos()
    first = await repos.pulls_in(folder, "HEAD")
    assert (first.numbers, len(first.main)) == ({12}, 2)
    assert await repos.pulls_in(folder, "HEAD") is first
    assert asked == ["rev-parse", "log"]
    assert await workflow.Repos().pulls_in(folder, "HEAD") is first
    assert asked == ["rev-parse", "log", "rev-parse"]  # the next look reads only where it is now
    commits(folder, "Later (#13)")
    assert (await workflow.Repos().pulls_in(folder, "HEAD")).numbers == {12, 13}


async def test_a_slow_disk_never_makes_the_page_late(client, db, shop, tmp_path, monkeypatch):
    commits(tmp_path / "live", "Widen (#12)")
    monkeypatch.setattr(workflow, "ROOT", tmp_path / "live")
    await db.execute("update projects set key = 'APX', github_repo = $1", APEX)
    for number in (12, 13, 14):
        await ask(client, db, project="APX", status="merged", **pr(number))
    given = []

    async def slow(folder, *arguments, timeout):
        given.append(timeout)
        raise workflow.GitFailed("no answer in time")
    monkeypatch.setattr(workflow, "git", slow)
    unsure = "Merged. APEX can’t tell whether it is deployed."
    assert [job["now"] for job in (await board(client))["jobs"]] == [unsure] * 3
    assert len(given) == 1 and given[0] <= workflow.GIT_SECONDS  # asked once for all three
    monkeypatch.setattr(workflow, "LOOK_SECONDS", 0)  # the time is up
    assert [job["now"] for job in (await board(client))["jobs"]] == [unsure] * 3
    assert len(given) == 1


# ── The page as a whole ───────────────────────────────────────────

async def test_it_rests_during_a_game_only(client):
    assert (await board(client))["rest"] is None
    await client.put("/api/gpu/holds/manual", json={"level": "in_use", "minutes": 30})
    assert (await board(client))["rest"] is None
    await client.put("/api/gpu/holds/manual", json={"level": "gaming", "minutes": 30})
    assert (await board(client))["rest"] == "Hunter is gaming"


async def test_it_needs_a_login_and_changes_nothing(client, anon, db, shop, idea):
    assert (await anon.get("/api/workflow")).status_code == 401
    await ask(client, db)
    tables = ("ideas", "change_requests", "approval_requests", "events", "projects")
    async def all_rows():
        return [await db.fetch(f"select * from {table} order by id") for table in tables]
    before = await all_rows()
    await board(client)
    assert await all_rows() == before


async def test_every_stage_is_listed_in_order(client):
    now = await board(client)
    assert [stage["id"] for stage in now["stages"]] == ["idea", "spec", "approval", "build", "review", "live"]
    assert (now["jobs"], now["backlog"], now["other_approvals"], now["paused"]) == ([], 0, 0, False)
