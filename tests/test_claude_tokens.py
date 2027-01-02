"""Claude Code's token use as an APEX metric (Ledger): its session logs (src/ledger/claude_tokens.py),
its OpenTelemetry metrics (src/ledger/claude_otel.py), GET /api/costs/claude-code and /costs."""
import gzip
import json
import os
from types import SimpleNamespace

import pytest

from src.ledger import claude_tokens
from tests.test_projects import with_a_removed_projects_key

OTEL_KEY = "test-claude-otel-key-0123456789-abcdefgh"


def now_ns() -> int:
    """Points are made from the real clock: the report's window is the last N days."""
    import time
    return time.time_ns()


def answer(session, msg, *, req="req_1", model="claude-opus-4-1", cwd="/home/h/repos/apex-control",
           at="2026-12-28T10:00:00Z", inp=10, out=20, read=300, write=40, entrypoint="cli", **extra):
    return {"type": "assistant", "sessionId": session, "requestId": req, "cwd": cwd,
            "timestamp": at, "entrypoint": entrypoint, "uuid": f"u-{msg}", **extra,
            "message": {"id": msg, "model": model, "role": "assistant",
                        "content": [{"type": "text", "text": "SECRET ANSWER TEXT"}],
                        "usage": {"input_tokens": inp, "output_tokens": out,
                                  "cache_read_input_tokens": read,
                                  "cache_creation_input_tokens": write}}}


def prompt(session):
    return {"type": "user", "sessionId": session, "timestamp": "2026-12-28T09:59:00Z",
            "message": {"role": "user", "content": "SECRET PROMPT with usage and assistant words"}}


def write_log(path, *entries, partial: str = ""):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")
        f.write(partial)


def recent(minutes=5) -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


@pytest.fixture
def logs(tmp_path, monkeypatch):
    folder = tmp_path / "projects"
    folder.mkdir()
    setting(monkeypatch, "claude_usage_logs", str(folder))
    return folder


def setting(monkeypatch, name, value):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), name, value)


async def new_project(client, name, key, local_path=None):
    res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key,
                                                   **({"local_path": local_path} if local_path else {})})
    assert res.status_code == 201, res.text
    return res.json()


async def report(client, days=30):
    res = await client.get(f"/api/costs/claude-code?days={days}")
    assert res.status_code == 200, res.text
    return res.json()


# ── Reading a log line ───────────────────────────────────────────

def line(entry) -> bytes:
    return (json.dumps(entry) + "\n").encode()


def test_an_answer_keeps_only_its_ids_model_time_and_tokens():
    a = claude_tokens.answer_of(line(answer("s1", "msg_1")))
    assert (a.key, a.session_id, a.model, a.entrypoint) == ("msg_1:req_1", "s1", "claude-opus-4-1", "cli")
    assert (a.input, a.output, a.cache_read, a.cache_creation) == (10, 20, 300, 40)
    assert "SECRET" not in repr(a)


@pytest.mark.parametrize("entry", [
    prompt("s1"),
    answer("s1", "msg_1", model="<synthetic>"),
    answer("s1", "msg_1", inp=0, out=0, read=0, write=0),
    answer("bad session id!", "msg_1"),
    answer("s1", "msg_1", at="yesterday"),
    {**answer("s1", "msg_1"), "type": "user"},
])
def test_lines_that_are_not_answers_are_skipped(entry):
    assert claude_tokens.answer_of(line(entry)) is None


def test_odd_values_count_as_nothing_and_odd_entrypoints_are_dropped():
    a = claude_tokens.answer_of(line(answer("s1", "msg_1", inp=-5, out="7", read=2.5, write=True,
                                            entrypoint="Not An Entrypoint")))
    assert a is None  # nothing left to count
    a = claude_tokens.answer_of(line(answer("s1", "msg_1", inp=3, out="7", entrypoint="x" * 40)))
    assert (a.input, a.output, a.entrypoint) == (3, 0, None)


def test_broken_json_is_skipped():
    assert claude_tokens.answer_of(b'{"type": "assistant", "usage": ') is None


# ── Reading the log files ─────────────────────────────────────────

async def test_scan_saves_answers_once_with_their_project_and_kind_of_run(client, db, logs, tmp_path):
    repo = tmp_path / "repos" / "apex-control"
    repo.mkdir(parents=True)
    apx = await new_project(client, "APEX", "APX", local_path=str(repo))
    dcl = await new_project(client, "DIY Cutlist", "DCL", local_path=str(tmp_path / "repos" / "dcl"))
    session_file = logs / "-home-h-repos-apex-control" / "s1.jsonl"
    write_log(session_file, prompt("s1"),
              answer("s1", "msg_1", cwd=str(repo / "src")),
              # The same answer on its next line, with the output counted to its end
              answer("s1", "msg_1", cwd=str(repo / "src"), out=55),
              answer("s1", "msg_2", req="req_2", cwd=str(repo), model="claude-haiku-4-5"))
    # A subagent's log in the session's folder, and a resumed session that copied msg_2
    write_log(logs / "-home-h-repos-apex-control" / "s1" / "subagents" / "agent-1.jsonl",
              answer("s1", "msg_3", req="req_3", cwd=str(repo)))
    write_log(logs / "-home-h-repos-apex-control" / "s2.jsonl",
              answer("s2", "msg_2", req="req_2", cwd=str(repo), model="claude-haiku-4-5"))
    write_log(logs / "wt" / "s3.jsonl",
              answer("s3", "msg_4", req="req_4",
                     cwd=str(tmp_path / "forge-worktrees" / "worker" / "DCL-12")),
              answer("s3", "msg_5", req="req_5", cwd=str(tmp_path / "forge-worktrees" / "hal-1")))

    result = await claude_tokens.scan()
    assert (result.files, result.files_read, result.errors) == (4, 4, [])
    rows = {r["key"]: r for r in await db.fetch("select * from claude_log_messages")}
    assert set(rows) == {"msg_1:req_1", "msg_2:req_2", "msg_3:req_3", "msg_4:req_4", "msg_5:req_5"}
    one = rows["msg_1:req_1"]
    assert (one["output_tokens"], one["input_tokens"], one["cache_read_tokens"]) == (55, 10, 300)
    assert str(one["project_id"]) == apx["id"] and one["origin"] == "other"
    assert str(rows["msg_4:req_4"]["project_id"]) == dcl["id"]
    assert rows["msg_4:req_4"]["origin"] == "worker"
    assert rows["msg_5:req_5"]["origin"] == "forge" and rows["msg_5:req_5"]["project_id"] is None
    # Nothing but counts is stored
    dump = json.dumps([dict(r) for r in rows.values()], default=str)
    assert "SECRET" not in dump

    # Nothing new: nothing is read again
    again = await claude_tokens.scan()
    assert (again.files_read, again.answers) == (0, 0)


async def test_scan_reads_only_what_was_added_and_waits_for_a_whole_line(client, db, logs):
    path = logs / "f" / "s1.jsonl"
    half = json.dumps(answer("s1", "msg_2", req="req_2"))
    write_log(path, answer("s1", "msg_1"), partial=half[:40])
    await claude_tokens.scan()
    assert await db.fetchval("select count(*) from claude_log_messages") == 1
    with open(path, "a", encoding="utf-8") as f:
        f.write(half[40:] + "\n")
    result = await claude_tokens.scan()
    assert result.answers == 1
    assert await db.fetchval("select count(*) from claude_log_messages") == 2


async def test_a_replaced_file_is_read_again_without_counting_twice(client, db, logs):
    path = logs / "f" / "s1.jsonl"
    write_log(path, answer("s1", "msg_1"), answer("s1", "msg_2", req="req_2"))
    await claude_tokens.scan()
    os.remove(path)
    write_log(path, answer("s1", "msg_1"))  # shorter, and a new file
    result = await claude_tokens.scan()
    assert result.files_read == 1
    assert await db.fetchval("select sum(input_tokens) from claude_log_messages") == 20


async def test_a_file_rewritten_in_place_is_read_from_the_start(client, db, logs):
    path = logs / "f" / "s1.jsonl"
    write_log(path, answer("s1", "msg_1"))
    await claude_tokens.scan()
    inode = os.stat(path).st_ino
    # Another log on the same inode, longer than what was read: its start differs
    with open(path, "w", encoding="utf-8") as f:
        f.write(json.dumps(answer("s2", "msg_2", req="r2")) + "\n")
        f.write(json.dumps(answer("s2", "msg_3", req="r3")) + "\n")
    assert os.stat(path).st_ino == inode
    result = await claude_tokens.scan()
    assert result.answers == 2
    assert await db.fetchval("select count(*) from claude_log_messages") == 3


async def test_an_answer_read_again_takes_the_project_known_now(client, db, logs, tmp_path):
    repo = tmp_path / "repos" / "late"
    path = logs / "f" / "s1.jsonl"
    write_log(path, answer("s1", "msg_1", cwd=str(repo), entrypoint="x" * 40))
    await claude_tokens.scan()
    assert await db.fetchval("select project_id from claude_log_messages") is None
    late = await new_project(client, "Late", "LAT", local_path=str(repo))
    os.remove(path)
    write_log(path, answer("s1", "msg_1", cwd=str(repo)))
    await claude_tokens.scan()
    row = await db.fetchrow("select project_id, entrypoint from claude_log_messages")
    assert (str(row["project_id"]), row["entrypoint"]) == (late["id"], "cli")


async def test_every_file_looked_at_counts_as_read(client, db, logs):
    write_log(logs / "f" / "s1.jsonl", answer("s1", "msg_1"))
    await claude_tokens.scan()
    await db.execute("update claude_log_files set scanned_at = now() - interval '3 hours'")
    await claude_tokens.scan()  # nothing new in the file
    assert await db.fetchval(
        "select scanned_at > now() - interval '1 minute' from claude_log_files")


async def test_tokens_by_hand_with_the_logs_off_is_no_failure(monkeypatch, capsys):
    from src.ledger.__main__ import tokens
    setting(monkeypatch, "claude_usage_logs", "off")
    assert await tokens() == 0
    assert "off" in capsys.readouterr().out


async def test_a_folder_named_in_the_setting_must_be_there(monkeypatch, tmp_path):
    setting(monkeypatch, "claude_usage_logs", str(tmp_path / "missing"))
    result = await claude_tokens.scan()
    assert result.errors == [f"{tmp_path / 'missing'} is not a folder"]
    with pytest.raises(claude_tokens.ScanFailed):
        await claude_tokens.run_job()


async def test_off_reads_nothing(monkeypatch):
    setting(monkeypatch, "claude_usage_logs", "off")
    assert claude_tokens.log_dirs() == []
    result = await claude_tokens.scan()
    assert (result.folders, result.files) == ([], 0)


def test_symlinked_logs_are_not_followed(tmp_path):
    real = tmp_path / "elsewhere.jsonl"
    real.write_text(json.dumps(answer("s1", "msg_1")) + "\n")
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "link.jsonl").symlink_to(real)
    assert list(claude_tokens.log_files([tmp_path / "logs"])) == []


def test_a_git_worktree_elsewhere_belongs_to_its_checkout(tmp_path):
    repo, tree = tmp_path / "repos" / "voltforge", tmp_path / "somewhere" / "tree"
    (tree / "src" / "deep").mkdir(parents=True)
    (tree / ".git").write_text(f"gitdir: {repo}/.git/worktrees/tree\n")
    projects = claude_tokens.Projects([("vlf", "VLF", str(repo)), ("apx", "APX", None)])
    assert projects.project(str(tree)) == "vlf"
    assert projects.project(str(tree / "src" / "deep")) == "vlf"  # from a folder inside it
    assert projects.project(str(tmp_path / "nowhere")) is None
    assert projects.project("relative/path") is None
    # A main checkout's own .git folder ends the search
    (tmp_path / "plain" / ".git").mkdir(parents=True)
    assert claude_tokens.worktree_checkout(str(tmp_path / "plain")) is None


def test_the_worker_s_own_worktree_folder_counts_as_the_worker(tmp_path, monkeypatch):
    setting(monkeypatch, "claude_usage_worker_root", str(tmp_path / "trees"))
    projects = claude_tokens.Projects([("apx", "APX", None)])
    cwd = str(tmp_path / "trees" / "APX-3" / "src")
    assert projects.project(cwd) == "apx"
    assert claude_tokens.origin_of(cwd) == "worker"
    assert claude_tokens.origin_of(str(tmp_path / "elsewhere")) == "other"
    # The default worker folder still counts
    assert claude_tokens.origin_of("/home/h/forge-worktrees/worker/APX-1") == "worker"


async def test_a_folder_that_cannot_be_listed_is_reported_and_keeps_its_files(
        client, db, logs, monkeypatch):
    write_log(logs / "locked" / "s1.jsonl", answer("s1", "msg_1"))
    write_log(logs / "open" / "s2.jsonl", answer("s2", "msg_2", req="r2"))
    await claude_tokens.scan()
    real = os.scandir

    def scandir(path="."):
        if os.path.normpath(path) == str(logs / "locked"):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)
    monkeypatch.setattr(os, "scandir", scandir)
    result = await claude_tokens.scan()
    assert result.errors == [f"could not list {logs / 'locked'}"]
    # Its file's place is kept, so nothing is read twice once it can be listed again
    assert await db.fetchval("select count(*) from claude_log_files") == 2


async def test_a_folder_named_with_dots_keeps_its_files_places_too(
        client, db, tmp_path, monkeypatch):
    (tmp_path / "x").mkdir()
    write_log(tmp_path / "logs" / "a" / "s1.jsonl", answer("s1", "msg_1"))
    setting(monkeypatch, "claude_usage_logs", str(tmp_path / "x" / ".." / "logs"))
    await claude_tokens.scan()
    assert await db.fetchval("select path from claude_log_files") == str(
        tmp_path / "logs" / "a" / "s1.jsonl")
    real = os.scandir

    def scandir(path="."):
        if os.path.normpath(path) == str(tmp_path / "logs"):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)
    monkeypatch.setattr(os, "scandir", scandir)
    await claude_tokens.scan()
    assert await db.fetchval("select count(*) from claude_log_files") == 1


async def test_a_file_that_cannot_be_opened_is_reported(client, db, logs, monkeypatch):
    path = logs / "f" / "s1.jsonl"
    write_log(path, answer("s1", "msg_1"))
    real = os.open

    def opener(name, *args, **kwargs):
        if str(name) == str(path):
            raise PermissionError(13, "Permission denied", str(name))
        return real(name, *args, **kwargs)
    monkeypatch.setattr(os, "open", opener)
    result = await claude_tokens.scan()
    assert result.errors == ["s1.jsonl: PermissionError"]
    with pytest.raises(claude_tokens.ScanFailed):
        await claude_tokens.run_job()


# ── Taking in the live metrics ────────────────────────────────────

def otel_body(points, *, temporality=1, service="claude-code", resource=(), metric="claude_code.token.usage"):
    attrs = [{"key": "service.name", "value": {"stringValue": service}},
             {"key": "user.email", "value": {"stringValue": "someone@example.com"}}, *resource]
    return {"resourceMetrics": [{"resource": {"attributes": attrs}, "scopeMetrics": [{
        "scope": {"name": "com.anthropic.claude_code"},
        "metrics": [
            {"name": "claude_code.cost.usage", "sum": {"dataPoints": [], "aggregationTemporality": 1}},
            {"name": metric, "unit": "tokens", "sum": {
                "aggregationTemporality": temporality, "isMonotonic": True,
                "dataPoints": points}}]}]}]}


def otel_point(session, kind, value, start, end, model="claude-opus-4-1"):
    return {"attributes": [{"key": "type", "value": {"stringValue": kind}},
                           {"key": "model", "value": {"stringValue": model}},
                           {"key": "session.id", "value": {"stringValue": session}},
                           {"key": "user.account_uuid", "value": {"stringValue": "acct"}}],
            "startTimeUnixNano": str(start), "timeUnixNano": str(end), "asDouble": value}


@pytest.fixture
def otel_on(monkeypatch):
    setting(monkeypatch, "apex_claude_otel_key", OTEL_KEY)


async def send(anon, body, key=OTEL_KEY, **headers):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return await anon.post("/api/claude-otel/v1/metrics", content=raw, headers={
        "content-type": "application/json", **({"authorization": f"Bearer {key}"} if key else {}),
        **headers})


async def test_the_receiver_is_off_without_its_key(anon, monkeypatch):
    setting(monkeypatch, "apex_claude_otel_key", "")
    for key in (OTEL_KEY, "", None):
        assert (await send(anon, otel_body([]), key=key)).status_code == 401


async def test_the_receiver_takes_only_its_own_key(anon, otel_on):
    from tests.conftest import INTERNAL_KEY
    assert (await send(anon, otel_body([]), key=None)).status_code == 401
    assert (await send(anon, otel_body([]), key=INTERNAL_KEY)).status_code == 401
    res = await anon.post("/api/claude-otel/v1/metrics", content=b"{}", headers={
        "content-type": "application/json", "x-bot-auth": INTERNAL_KEY})
    assert res.status_code == 401
    assert (await send(anon, otel_body([]))).status_code == 200


async def test_only_json_is_taken(anon, otel_on):
    res = await send(anon, b"\x0a\x00", **{"content-type": "application/x-protobuf"})
    assert res.status_code == 415 and "http/json" in res.json()["detail"]
    res = await send(anon, b"not json at all")
    assert res.status_code == 400 and res.json()["detail"] == "The body is not JSON"


async def test_delta_points_count_once_even_when_sent_again(anon, db, otel_on):
    t = now_ns()
    body = otel_body([otel_point("s1", "input", 10, t - 60_000_000_000, t),
                      otel_point("s1", "cacheRead", 300.0, t - 60_000_000_000, t),
                      otel_point("s1", "output", 20, t, t + 1)])
    for _ in range(2):
        res = await send(anon, body)
        assert res.status_code == 200 and res.json() == {}
    rows = await db.fetch("select kind, tokens, total from claude_otel_points order by kind")
    assert [(r["kind"], r["tokens"], r["total"]) for r in rows] == [
        ("cache_read", 300, None), ("input", 10, None), ("output", 20, None)]
    # Only the numbers: nothing else from the request is kept
    dump = json.dumps([dict(r) for r in await db.fetch("select * from claude_otel_points")], default=str)
    assert "example.com" not in dump and "acct" not in dump


async def test_a_cumulative_series_counts_what_each_total_added(anon, db, otel_on):
    t = now_ns()
    start = t - 600_000_000_000
    for end, total in ((t - 120_000_000_000, 100), (t - 60_000_000_000, 250),
                       (t - 90_000_000_000, 180),  # late, older than the newest: adds nothing
                       (t, 40)):  # the series started again
        assert (await send(anon, otel_body([otel_point("s1", "output", total, start, end)],
                                           temporality=2))).status_code == 200
    rows = await db.fetch("select tokens, total from claude_otel_points order by time_ns")
    # The late 180 takes its 80 from the 250 after it: each interval keeps its own tokens
    assert [(r["tokens"], r["total"]) for r in rows] == [(100, 100), (80, 180), (70, 250), (40, 40)]
    # Sent again: nothing changes
    await send(anon, otel_body([otel_point("s1", "output", 180, start, t - 90_000_000_000)],
                               temporality=2))
    assert await db.fetchval("select sum(tokens) from claude_otel_points") == 290


async def test_list_values_where_names_belong_are_refused_not_an_error(anon, db, otel_on):
    t = now_ns()
    body = otel_body([otel_point("s1", "input", 10, t - 1, t)], temporality=[])
    res = await send(anon, body)
    assert res.status_code == 200 and res.json()["partialSuccess"]["rejectedDataPoints"] == "1"
    odd = otel_point("s1", "input", 10, t - 1, t)
    odd["attributes"][0]["value"] = {"stringValue": ["input"]}
    res = await send(anon, otel_body([odd]))
    assert res.status_code == 200 and res.json()["partialSuccess"]["rejectedDataPoints"] == "1"
    assert await db.fetchval("select count(*) from claude_otel_points") == 0


async def test_live_points_keep_the_project_their_key_had(client, anon, db, otel_on):
    old = await new_project(client, "VoltForge", "VLF")
    t = now_ns()
    labels = [{"key": "apex.project", "value": {"stringValue": "VLF"}}]
    await send(anon, otel_body([otel_point("s1", "output", 8, t - 10, t)], resource=labels))
    assert (await client.delete(f"/api/projects/{old['id']}")).status_code in (200, 204)
    await with_a_removed_projects_key(client, db, "VLF", name="Another VLF")
    body = await report(client)
    [row] = body["projects"]
    assert row["project"]["id"] == old["id"] and row["project"]["deleted"] is True
    # The same session goes on after the key moved: its new points are the new project's
    await send(anon, otel_body([otel_point("s1", "output", 5, t, t + 10)], resource=labels))
    body = await report(client)
    rows = {r["project"]["name"]: r for r in body["projects"]}
    assert rows["VoltForge"]["live"]["total"] == 8 and rows["Another VLF"]["live"]["total"] == 5
    assert rows["VoltForge"]["sessions"] == rows["Another VLF"]["sessions"] == 1
    assert body["session_count"] == 1


async def test_points_with_no_session_id_count_but_make_no_session(client, anon, db, otel_on):
    t = now_ns()
    nameless = otel_point("", "output", 30, t - 10, t)
    other = otel_point("", "output", 12, t - 20, t - 10)
    await send(anon, otel_body([nameless, other]))
    await send(anon, otel_body([otel_point("s1", "output", 5, t - 10, t)]))
    body = await report(client)
    assert body["totals"]["live"]["total"] == 47 and body["live_unnamed"] == 42
    assert body["session_count"] == 1 and [s["session"] for s in body["sessions"]] == ["s1"]
    assert body["check"] == {"both": 0, "logs_only": 0, "live_only": 1, "differ": 0}
    [row] = body["projects"]
    assert row["sessions"] == 1 and row["live"]["total"] == 47


def test_times_as_strings_numbers_or_long_bits():
    from src.ledger.claude_otel import nanos
    t = 1_766_900_000_123_456_789
    assert nanos(str(t)) == nanos(t) == t
    assert nanos({"low": (t & 0xFFFFFFFF) - 2**32 if t & 0x80000000 else t & 0xFFFFFFFF,
                  "high": t >> 32}) == t
    assert nanos("-5") is None and nanos(0) is None and nanos(True) is None and nanos("1e9") is None


async def test_points_from_other_services_or_metrics_are_dropped(anon, db, otel_on):
    t = now_ns()
    point = otel_point("s1", "input", 10, t - 1, t)
    await send(anon, otel_body([point], service="something-else"))
    await send(anon, otel_body([point], metric="claude_code.other"))
    assert await db.fetchval("select count(*) from claude_otel_points") == 0


async def test_unreadable_points_are_refused_and_counted(anon, db, otel_on):
    t = now_ns()
    good = otel_point("s1", "input", 10, t - 1, t)
    res = await send(anon, otel_body([good, otel_point("s1", "mystery", 1, t - 1, t),
                                      otel_point("s1", "output", -4, t - 1, t),
                                      {**good, "timeUnixNano": "soon"}]))
    assert res.json()["partialSuccess"]["rejectedDataPoints"] == "3"
    assert await db.fetchval("select count(*) from claude_otel_points") == 1


async def test_gzip_bodies_are_taken_and_huge_ones_refused(anon, db, otel_on):
    t = now_ns()
    body = json.dumps(otel_body([otel_point("s1", "input", 10, t - 1, t)])).encode()
    res = await send(anon, gzip.compress(body), **{"content-encoding": "gzip"})
    assert res.status_code == 200
    assert await db.fetchval("select count(*) from claude_otel_points") == 1
    bomb = gzip.compress(b"[" + b" " * (20 * 1024 * 1024) + b"]")
    assert (await send(anon, bomb, **{"content-encoding": "gzip"})).status_code == 413


async def test_a_launch_s_labels_are_kept_only_when_well_formed(anon, db, otel_on):
    t = now_ns()
    labels = [{"key": "apex.origin", "value": {"stringValue": "duet"}},
              {"key": "apex.project", "value": {"stringValue": "apx; drop"}}]
    await send(anon, otel_body([otel_point("s1", "input", 10, t - 1, t)], resource=labels))
    row = await db.fetchrow("select origin, project_key from claude_otel_points")
    assert (row["origin"], row["project_key"]) == ("duet", None)


# ── The report ────────────────────────────────────────────────────

async def test_report_with_nothing(client):
    body = await report(client)
    assert body["totals"]["logs"]["total"] == body["totals"]["live"]["total"] == 0
    assert body["projects"] == body["sessions"] == body["by_day"] == []
    assert body["live_state"]["on"] is False
    assert body["check"] == {"both": 0, "logs_only": 0, "live_only": 0, "differ": 0}


async def test_report_puts_both_sources_side_by_side(client, anon, db, logs, tmp_path, otel_on):
    repo = tmp_path / "repos" / "apex-control"
    apx = await new_project(client, "APEX", "APX", local_path=str(repo))
    await new_project(client, "VoltForge", "VLF")
    write_log(logs / "a" / "s1.jsonl",
              answer("s1aaaaaaaa", "msg_1", cwd=str(repo), at=recent(30), inp=1000, out=2000,
                     read=30000, write=4000),
              answer("s2bbbbbbbb", "msg_2", req="r2", cwd="/tmp/elsewhere", at=recent(20),
                     inp=5, out=5, read=0, write=0))
    # An old session in the logs, live now: it still gets its project
    write_log(logs / "a" / "s4.jsonl",
              answer("s4dddddddd", "msg_9", req="r9", cwd=str(repo), at=recent(60 * 24 * 40)))
    await claude_tokens.scan()
    t = now_ns()
    await send(anon, otel_body([
        otel_point("s1aaaaaaaa", "input", 1000, t - 10, t), otel_point("s1aaaaaaaa", "output", 2000, t - 10, t),
        otel_point("s1aaaaaaaa", "cacheRead", 30500, t - 10, t),
        otel_point("s1aaaaaaaa", "cacheCreation", 4000, t - 10, t),
        otel_point("s3cccccccc", "output", 99999, t - 10, t),
        otel_point("s4dddddddd", "output", 70, t - 10, t)]))
    await send(anon, otel_body([otel_point("s5eeeeeeee", "output", 8, t - 10, t)],
                               resource=[{"key": "apex.project", "value": {"stringValue": "VLF"}},
                                         {"key": "apex.origin", "value": {"stringValue": "duet"}}]))

    body = await report(client)
    assert body["totals"]["logs"] == {"input": 1005, "output": 2005, "cache_read": 30000,
                                      "cache_creation": 4000, "total": 37010}
    assert body["totals"]["live"]["total"] == 37500 + 99999 + 70 + 8
    projects = {(r["project"] or {}).get("key"): r for r in body["projects"]}
    assert projects["APX"]["sessions"] == 2  # s1, and s4 by its old logs
    assert projects["APX"]["logs"]["total"] == 37000 and projects["APX"]["live"]["total"] == 37570
    assert projects["VLF"]["live"]["total"] == 8
    assert projects[None]["sessions"] == 2  # s2 (a folder of no project) and s3
    origins = {r["origin"]: r["sessions"] for r in body["origins"]}
    assert origins == {"other": 4, "duet": 1}
    sessions = {s["session"]: s for s in body["sessions"]}
    assert sessions["s1aaaaaa"]["agree"] is True  # 500 apart
    assert sessions["s3cccccc"]["agree"] is None and sessions["s2bbbbbb"]["agree"] is None
    assert sessions["s1aaaaaa"]["project"]["id"] == apx["id"]
    assert body["check"] == {"both": 1, "logs_only": 1, "live_only": 3, "differ": 0}
    assert body["session_count"] == 5
    assert body["by_day"] and sum(d["logs"]["total"] for d in body["by_day"]) == 37010
    assert {m["model"] for m in body["models"]} == {"claude-opus-4-1"}
    assert body["logs_state"]["files"] == 2 and body["live_state"]["on"] is True


async def test_sessions_far_apart_are_marked(client, anon, db, logs, otel_on):
    write_log(logs / "a" / "s1.jsonl", answer("s1", "msg_1", at=recent(5), inp=0, out=100_000,
                                              read=0, write=0))
    await claude_tokens.scan()
    t = now_ns()
    await send(anon, otel_body([otel_point("s1", "output", 50_000, t - 10, t)]))
    body = await report(client)
    assert body["sessions"][0]["agree"] is False
    assert body["check"]["differ"] == 1


async def test_the_window_leaves_older_answers_out(client, db, logs):
    write_log(logs / "a" / "s1.jsonl", answer("s1", "msg_1", at=recent(60 * 24 * 10)),
              answer("s1", "msg_2", req="r2", at=recent(5)))
    await claude_tokens.scan()
    assert (await report(client, days=7))["totals"]["logs"]["total"] == 370
    assert (await report(client, days=30))["totals"]["logs"]["total"] == 740


async def test_the_report_needs_a_login(anon):
    assert (await anon.get("/api/costs/claude-code")).status_code == 401


# ── Settings, the Forge worker and /costs ─────────────────────────

def test_the_otel_key_must_be_its_own(monkeypatch):
    from pydantic import ValidationError
    from src.config import Settings
    from tests.conftest import INTERNAL_KEY
    monkeypatch.setenv("APEX_CLAUDE_OTEL_KEY", INTERNAL_KEY)
    with pytest.raises(ValidationError, match="key of its own"):
        Settings()
    monkeypatch.setenv("APEX_CLAUDE_OTEL_KEY", "short")
    with pytest.raises(ValidationError, match="at least"):
        Settings()


def test_the_forge_worker_labels_claude_code_s_metrics(monkeypatch):
    from src.forge_worker.worker import Worker
    worker = Worker.__new__(Worker)
    worker.settings = SimpleNamespace(gh_config_dir=None)
    env = worker.claude_env(SimpleNamespace(project_key="APX"))
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == "apex.origin=worker,apex.project=APX"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    env = worker.claude_env(SimpleNamespace(project_key="bad,key=x"))
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == "apex.origin=worker"


def test_costs_tokens_text():
    from src.telegram_bot.bot import token_count, tokens_text
    assert [token_count(n) for n in (0, 999, 1000, 45_600, 12_340_000)] == ["0", "999", "1k", "45.6k", "12.3M"]
    zero = {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0, "total": 0}
    some = {"input": 1000, "output": 2000, "cache_read": 3_000_000, "cache_creation": 4000,
            "total": 3_007_000}
    body = {"days": 30, "totals": {"logs": some, "live": zero},
            "logs_state": {"on": True}, "live_state": {"on": False},
            "projects": [{"project": {"key": "APX", "apex_id": "A-1"}, "sessions": 3,
                          "logs": some, "live": zero},
                         {"project": None, "sessions": 1, "logs": some, "live": zero}],
            "check": {"differ": 1}}
    text = tokens_text(body)
    assert "From the logs: 3M (1k in, 2k out, 3M cache read, 4k cache write)" in text
    assert "Live: none" in text
    assert "APX: 3M in 3 sessions" in text and "no project: 3M in 1 session" in text
    assert "1 session differs" in text
    empty = tokens_text({**body, "totals": {"logs": zero, "live": zero},
                         "logs_state": {"on": False}, "live_state": {"on": False}})
    assert "none counted yet: the session logs and the live metrics are both off" in empty
