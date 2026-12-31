"""The decision journal: its API, docs/decisions.md, the handoff, /decide in Telegram and the command
line, with a real database."""
import re
import uuid
from datetime import datetime, timedelta

import pytest

from src.scribe import decisions as journal
from src.scribe.store import zone
from src.telegram_bot import plain
from src.telegram_bot.plain import ASK, RUN, UNCLEAR, Understood
from tests.conftest import alembic
from tests.test_austin_projects import bot, send  # noqa: F401  (bot is a fixture)
from tests.test_auto_handoff import DOCS

KEY_LIKE = "sk-" + "aB3dE5gH7jK9mN1pQ2rS4tU6vW8xY0zA"  # put together, so no scanner takes it for one


@pytest.fixture(autouse=True)
def base(tmp_path, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "scribe_docs_dir", str(tmp_path / "docs"))
    return tmp_path / "docs"


@pytest.fixture
async def apx(client, db):
    import json
    res = await client.post("/api/projects", json={
        "name": "APEX Control", "type": "infrastructure", "key": "APX", "stage": "active-development",
        "short_description": "Runs projects"})
    assert res.status_code == 201, res.text
    await db.execute("update projects set metadata = $1", json.dumps({"docs": DOCS}))
    return res.json()


@pytest.fixture
def log(client, apx):
    async def log(decision="Backups go to Google Drive", why="Free up to 15 GB", status=201, **more):
        res = await client.post("/api/decisions", json={
            "project_id": apx["id"], "decision_made": decision, "rationale": why, **more})
        assert res.status_code == status, res.text
        return res.json()
    return log


async def refs(client, **params):
    body = (await client.get("/api/decisions", params=params)).json()
    assert body["total"] == len(body["decisions"])
    return [d["ref"] for d in body["decisions"]]


# ── The API ───────────────────────────────────────────────────────

async def test_a_decision_gets_the_next_number_a_title_and_the_owner(client, db, apx, log):
    first = await log()
    assert (first["ref"], first["title"], first["made_by"], first["context"], first["options_considered"],
            first["replaced_by"], first["replaces"]) == (
        "D-001", "Backups go to Google Drive", "Hunter Lazenby", None, [], None, [])
    assert first["date"] == datetime.now(zone()).date().isoformat()
    assert first["project"]["key"] == "APX"
    second = await log("Use one repo. The parts change together.", title=" ", made_by="Claude Code",
                       context="Two repos were hard to keep in step", options_considered=["Two repos", " "],
                       revisit_trigger="A second person joins", date="2026-11-02")
    assert (second["ref"], second["title"], second["date"]) == ("D-002", "Use one repo", "2026-11-02")
    assert second["options_considered"] == ["Two repos"] and second["made_by"] == "Claude Code"
    event = await db.fetchrow("select * from events where kind = 'decision.created' order by seq limit 1")
    assert event["module"] == "scribe" and "Google" not in event["payload"]


async def test_decisions_logged_and_deleted_at_once_take_turns(client, db, apx, log):
    import asyncio
    first = [await log(f"First {n}") for n in range(4)]
    made = await asyncio.gather(*(log(f"Number {n}") for n in range(8)),
                                *(client.delete(f"/api/decisions/{d['id']}") for d in first))
    assert sorted(d["ref"] for d in made[:8]) == [f"D-{n:03d}" for n in range(5, 13)]
    assert [res.status_code for res in made[8:]] == [200] * 4
    assert await db.fetchval("select metadata->'decisions_deleted' = '[1, 2, 3, 4]' from projects")
    # Two that take the place of the same one: only the first may
    both = await asyncio.gather(*(client.post("/api/decisions", json={
        "project_id": apx["id"], "decision_made": "Other", "rationale": "x", "instead_of": "D-5"})
        for _ in range(2)))
    assert sorted(res.status_code for res in both) == [201, 409]


async def test_the_list_is_newest_first_and_can_be_searched(client, apx, log):
    other = (await client.post("/api/projects", json={"name": "games", "type": "saas", "key": "GGD"})).json()
    await log("Old one", date="2026-01-05")
    await log("Backups go to Google Drive", "Free up to 15 GB")
    await log("Keep Grok", "A second look at 100% of the PRs", revisit_trigger="It costs over $30")
    await client.post("/api/decisions", json={"project_id": other["id"], "decision_made": "No ads",
                                              "rationale": "Readers leave"})
    assert await refs(client) == ["D-001", "D-003", "D-002", "D-001"]
    assert await refs(client, project_id=apx["id"]) == ["D-003", "D-002", "D-001"]
    assert await refs(client, q="grok prs") == ["D-003"]
    assert await refs(client, q="$30") == ["D-003"] and await refs(client, q="free drive") == ["D-002"]
    # % and _ are characters like others
    assert await refs(client, q="100%") == ["D-003"] and await refs(client, q="100_") == []
    page = (await client.get("/api/decisions", params={"limit": 1})).json()
    assert page["total"] == 4 and len(page["decisions"]) == 1
    page = (await client.get("/api/decisions", params={"offset": 3})).json()
    assert page["total"] == 4 and [d["title"] for d in page["decisions"]] == ["Old one"]
    await client.delete(f"/api/projects/{other['id']}")
    assert len(await refs(client)) == 3


async def test_a_new_decision_takes_an_old_ones_place(client, apx, log):
    await log()
    new = await log("Backups go to Backblaze", "Drive is full", instead_of="d-1")
    assert (new["ref"], new["replaces"]) == ("D-002", ["D-001"])
    assert await refs(client, standing=True) == ["D-002"]
    old = (await client.get("/api/decisions/1", params={"project_id": apx["id"]})).json()
    assert old["replaced_by"] == "D-002" and old["rationale"] == "Free up to 15 GB"
    assert "already replaced by D-002" in (await log(instead_of="D-001", status=409))["detail"]
    assert "no decision D-9" in (await log(instead_of="D-9", status=404))["detail"]
    assert len(await refs(client)) == 2  # the refused ones left nothing


@pytest.mark.parametrize("more, says", [
    ({"decision_made": " "}, "Say what was decided"), ({"rationale": ""}, "Say why"),
    ({"decision_made": None}, "Say what was decided"), ({"rationale": "*Missing*"}, "Say why"),
    ({"title": "x" * 201}, "The title can have 200"), ({"rationale": "x" * 5001}, "The reason can have 5000"),
    ({"options_considered": ["x"] * 21}, "At most 20 options"),
    ({"context": f"The key is {KEY_LIKE}"}, "looks like a key")])
async def test_what_the_documents_could_not_hold_is_refused(client, db, log, more, says):
    body = await log(**{"decision": "What", "why": "Why", "status": 422} | {
        {"decision_made": "decision", "rationale": "why"}.get(k, k): v for k, v in more.items()})
    assert says in body["detail"] and KEY_LIKE not in body["detail"]
    assert await db.fetchval("select count(*) from decisions") == 0


async def test_no_such_project_or_decision(client, apx, log):
    nobody = str(uuid.uuid4())
    for res in (await client.post("/api/decisions", json={"project_id": nobody, "decision_made": "x",
                                                          "rationale": "y"}),
                await client.patch(f"/api/decisions/{nobody}", json={"title": "x"}),
                await client.delete(f"/api/decisions/{nobody}"),
                await client.get("/api/decisions/D-001", params={"project_id": apx["id"]}),
                await client.get("/api/decisions/D-001", params={"project_id": nobody})):
        assert res.status_code == 404
    made = await log()
    await client.delete(f"/api/projects/{apx['id']}")
    assert (await client.patch(f"/api/decisions/{made['id']}", json={"title": "x"})).status_code == 404


async def test_a_correction_changes_only_what_is_sent(client, log):
    made = await log(revisit_trigger="It is full")
    url = f"/api/decisions/{made['id']}"
    after = (await client.patch(url, json={"decision_made": "Backups go to OneDrive"})).json()
    # The title was only the decision's own words, so it goes along
    assert after["title"] == "Backups go to OneDrive" and after["revisit_trigger"] == "It is full"
    after = (await client.patch(url, json={"title": "Backups", "revisit_trigger": None})).json()
    assert (after["title"], after["revisit_trigger"]) == ("Backups", None)
    after = (await client.patch(url, json={"decision_made": "They go to OneDrive"})).json()
    assert after["title"] == "Backups"  # a title of its own stays
    for wrong in ({"rationale": ""}, {"date": None}, {"replaced_by": "D-002"}, {"title": KEY_LIKE}):
        assert (await client.patch(url, json=wrong)).status_code == 422
    assert (await client.get("/api/decisions")).json()["decisions"][0] == after


async def test_a_deleted_one_leaves_no_gap_in_what_replaced_what(client, log):
    one = await log("One")
    two = await log("Two", instead_of="D-001")
    three = await log("Three", instead_of="D-002")
    assert (await client.delete(f"/api/decisions/{two['id']}")).status_code == 200
    left = {d["ref"]: d["replaced_by"] for d in (await client.get("/api/decisions")).json()["decisions"]}
    assert left == {"D-003": None, "D-001": "D-003"}
    await client.delete(f"/api/decisions/{three['id']}")
    assert (await client.get("/api/decisions")).json()["decisions"][0] == one
    # Their numbers may still be named in a handoff or a commit
    assert (await log("Four"))["ref"] == "D-004"


async def test_without_a_login_nothing_is_shown(anon):
    assert (await anon.get("/api/decisions")).status_code == 401


@pytest.mark.parametrize("decision, title", [
    ("Use Postgres.", "Use Postgres"), ("Use Postgres. It runs already.", "Use Postgres"),
    ("Stay on v1.2 of it", "Stay on v1.2 of it"), ("Use tools, e.g. ruff, in CI", "Use tools, e.g. ruff, in CI"),
    ("Limit backups to approx. 15 GB. It fits", "Limit backups to approx. 15 GB"),
    ("Move to the U.S. East region vs. Ohio. Closer", "Move to the U.S. East region vs. Ohio"),
    ("Yes. Backups go to Drive. It is free", "Yes. Backups go to Drive"),
    ("two\nlines", "two lines"), ("word " * 40, ("word " * 24).strip() + "…"), ("x" * 300, "x" * 120 + "…")])
def test_titles(decision, title):
    assert journal.title_from(decision) == title


# ── The documents and the handoff ─────────────────────────────────

async def sync(client, project):
    res = await client.post(f"/api/projects/{project['id']}/docs/sync")
    assert res.status_code == 200, res.text
    return res.json()


async def test_the_journal_is_in_the_projects_file_and_is_read_back(client, apx, log, base):
    await log("Backups go to Google Drive | for now", "It is free\n\n- up to 15 GB\n| and | quick |",
              context="Two\nlines", options_considered=["None", "A NAS"])
    await log("Backups go to Backblaze", "Drive is full", instead_of="D-001")
    assert (await sync(client, apx))["sync_status"] == "in_sync"
    file = base / "APX" / "docs" / "decisions.md"
    text = file.read_text()
    assert "Replaced by" in text and re.search(r"\| D-001 .*\| D-002 \|", text)
    before = (await client.get("/api/decisions")).json()
    assert (await sync(client, apx))["sync_status"] == "in_sync"
    assert (await client.get("/api/decisions")).json() == before
    # Emptied in the file, the old one stands again; and a row without a context can be added there
    head = next(line for line in text.splitlines() if line.startswith("| ID "))
    row = {"ID": "", "Title": "New", "Decision made": "By hand", "Rationale": "Quicker"}
    cells = [row.get(title.strip(), "") for title in head.strip("| ").split("|")]
    file.write_text(re.sub(r"(\| D-001 .*\|) D-002 \|", r"\1  |", text).rstrip()
                    + "\n| " + " | ".join(cells) + " |\n")
    assert (await sync(client, apx))["sync_status"] == "in_sync"
    assert await refs(client, standing=True) == ["D-003", "D-002", "D-001"]


@pytest.mark.parametrize("typed, fine", [
    ("D-002", True), ("D-020", False), ("D-001", False), ("D-003", False)])
async def test_replaced_by_in_a_file_must_lead_to_one_that_stands(client, apx, log, base, typed, fine):
    for what in ("One", "Two", "Three"):
        await log(what)
    await sync(client, apx)
    file = base / "APX" / "docs" / "decisions.md"
    # D-003 is given D-001 as what replaced it, so D-001 can't be replaced by D-003 as well
    text = re.sub(r"(\| D-001 .*\|)  \|", rf"\1 {typed} |", file.read_text())
    if typed == "D-003":
        text = re.sub(r"(\| D-003 .*\|)  \|", r"\1 D-001 |", text)
    file.write_text(text)
    docs = await sync(client, apx)
    assert (docs["sync_status"] == "in_sync") is fine
    assert ("D-001" in await refs(client, standing=True)) is not fine
    if not fine:
        assert "Decision log, D-001: Replaced by must be the ID of a later decision" in str(docs["sync_details"])


async def test_a_deleted_ones_number_is_not_taken_in_a_file_either(client, apx, log, base):
    await log("One")
    two = await log("Two")
    await client.delete(f"/api/decisions/{two['id']}")
    await sync(client, apx)
    file = base / "APX" / "docs" / "decisions.md"
    text = file.read_text()

    async def add(ref):
        row = next(line for line in text.splitlines() if line.startswith("| D-001 "))
        file.write_text(text.rstrip() + "\n" + row.replace("| D-001 ", f"| {ref} ").replace("One", "By hand") + "\n")
        return await sync(client, apx)
    assert "a new row has an ID that is already used" in str((await add("D-002"))["sync_details"])
    assert (await add(""))["sync_status"] == "in_sync"
    assert await refs(client) == ["D-003", "D-001"]


async def test_a_file_from_before_the_journal_is_only_written_anew(client, db, apx, log, base):
    """APEX's last file has no "Replaced by" column: that is no change someone made."""
    await log(context="c")
    await sync(client, apx)
    file = base / "APX" / "docs" / "decisions.md"
    old = "\n".join(re.sub(r"[^|]*\|$", "", line) if line.startswith("|") else line
                    for line in file.read_text().splitlines()) + "\n"
    assert "Replaced by" not in old and "Revisit trigger" in old
    file.write_text(old)
    await db.execute("update doc_sync_states set written_files = jsonb_set(written_files, "
                     "'{docs/decisions.md}', to_jsonb($1::text))", old)
    await log("Another")
    assert (await sync(client, apx))["sync_status"] == "in_sync"
    assert "Replaced by" in file.read_text() and len(await refs(client, standing=True)) == 2


async def test_every_handoff_names_what_stands(client, apx, log):
    for n in range(1, 11):
        await log(f"Decision number {n}", date=f"2026-12-{n:02d}")
    await log("Another tenth", instead_of="D-010", title="Tenth")
    made = (await client.post(f"/api/projects/{apx['id']}/handoffs/auto")).json()
    assert "- Decided: Decision number 1\n" in made["what_was_done"]  # not the same words twice
    assert made["what_was_done"].endswith("- Decided: Tenth: Another tenth")
    says = made["next_model_should"].split("\n\n")[1].splitlines()
    assert says[0].startswith("Already decided") and "docs/decisions.md" in says[0]
    assert says[1:3] == ["- D-011: Tenth", "- D-009: Decision number 9"]
    assert says[-2:] == ["- D-003: Decision number 3", "- and 2 earlier ones"]
    assert "D-010" not in made["next_model_should"]


async def test_a_quoted_handoff_does_not_name_a_replaced_decision(client, db, apx, log, base):
    await log()
    await client.post(f"/api/projects/{apx['id']}/handoffs/auto")
    file = base / "APX" / "docs" / "handoff.md"
    assert "- D-001: Backups go to Google Drive" in file.read_text()
    file.write_text(file.read_text().replace("Ask the owner what comes first", "Ask Hunter about the backups")
                    .replace("- D-001: Backups go to Google Drive",
                             "- Look at the tests first\n  and the log\n- D-001: Backups go to Google Drive\n"
                             "- (left out of scope) Move the old ones"))
    await sync(client, apx)
    await log("Backups go to Backblaze", instead_of="D-001")
    res = await client.post(f"/api/projects/{apx['id']}/handoffs/auto")
    assert res.status_code == 201, res.text
    says = res.json()["next_model_should"]
    assert "From the handoff of" in says and "Ask Hunter about the backups" in says
    assert "- D-002: Backups go to Backblaze" in says and "D-001" not in says
    assert says.count("Already decided") == 1
    assert "- Look at the tests first\n  and the log\n- (left out of scope) Move the old ones" in says


def test_what_apex_named_is_left_out_of_a_quote_and_nothing_else():
    from src.scribe.handoff import DECIDED, LEFT_OUT, _without_named
    named = f"{DECIDED}\n- D-002: One\n- {LEFT_OUT}\n- and 3 earlier ones"
    assert _without_named(f"Start.\n\n{named}\n\nFrom before") == "Start.\n\nFrom before"
    assert _without_named(f"Start.\n\n{named}\n- Mine\n\n- D-1: typed") == "Start.\n\n- Mine\n\n- D-1: typed"


# ── /decide ───────────────────────────────────────────────────────

async def test_decide_logs_a_decision(bot, client, apx):  # noqa: F811
    assert await send(bot, "/decide apx Backups go to Google Drive because it is free up to 15 GB") == (
        "D-001 logged for APEX Control: Backups go to Google Drive\nWhy: it is free up to 15 GB")
    reply = await send(bot, "/decide APX instead of D-1: Backblaze | Drive is full | It costs over $10")
    assert reply == ("D-002 logged for APEX Control: Backblaze\nWhy: Drive is full\n"
                     "Reopen if: It costs over $10\nIt takes the place of D-001.")
    today = datetime.now(zone()).date()
    day = f"{today.strftime('%b')} {today.day}, {today.year}"
    assert await send(bot, "/decide APX d-2") == (
        f"D-002 on APEX Control, {day} by Hunter Lazenby\nTook the place of D-001.\n\nBackblaze\n\n"
        "Why: Drive is full\nReopen if: It costs over $10")
    assert "No longer stands: D-002 took its place.\n\nBackups go" in await send(bot, "/decide APX D-001")
    assert await send(bot, "/decide APX") == (
        "APEX Control\nDecisions that stand (1):\nD-002 Backblaze\n\n/decide APX D-002 says why.")
    assert await send(bot, "/decide APX ? free drive") == (
        "APEX Control\nDecisions with those words (1):\nD-001 Backups go to Google Drive "
        "(replaced by D-002)\n\n/decide APX D-001 says why.")


@pytest.mark.parametrize("text, old", [
    ("instead of D-1:Backblaze because x", True), ("replace D-001 with Backblaze because x", True),
    ("Use Backblaze instead of D-1 drives because x", False)])
async def test_decide_reads_which_one_is_replaced(bot, apx, log, text, old):  # noqa: F811
    await log()
    assert ("takes the place of D-001" in await send(bot, f"/decide APX {text}")) is old


@pytest.mark.parametrize("text, expected", [
    ("Drive because it is free | It is full", ("Drive", "it is free", "It is full")),
    ("Drive | it is free", ("Drive", "it is free", None)),
    # As the usage says: after a because, a single | comes before what would reopen it
    ("Drive because of the price | it is full", ("Drive", "of the price", "it is full")),
    ("Drive because of the price | it is free | It is full",
     ("Drive because of the price", "it is free", "It is full")),
    ("Drive, because it is free because we use Google", ("Drive", "it is free because we use Google", None))])
async def test_decide_takes_the_parts_as_they_were_meant(bot, client, apx, text, expected):  # noqa: F811
    await send(bot, f"/decide APX {text}")
    (made,) = (await client.get("/api/decisions")).json()["decisions"]
    assert (made["decision_made"], made["rationale"], made["revisit_trigger"]) == expected


async def test_decide_without_a_reason_logs_nothing(bot, db, apx):  # noqa: F811
    for text in ("Use SQLite", "Use SQLite | ", "because it is quick"):
        assert "say why too" in await send(bot, f"/decide APX {text}")
    assert (await send(bot, "/decide APX | why")).startswith("Usage")
    assert (await send(bot, "/decide")).startswith("Usage")
    assert "No decisions are logged for APEX Control yet" in await send(bot, "/decide APX")
    assert "No decision on APEX Control has all of those words" in await send(bot, "/decide APX ? x")
    assert "no such decision" in await send(bot, "/decide APX D-4")
    assert "no decision D-4" in await send(bot, "/decide APX instead of D-4: a because b")
    assert "Edited messages are not added" in await send(bot, "/decide APX a because b", edited=True)
    assert await db.fetchval("select count(*) from decisions") == 0


async def test_a_long_list_in_telegram_is_cut(bot, apx, log):  # noqa: F811
    for n in range(12):
        await log(f"Number {n}")
    reply = await send(bot, "/decide APX")
    assert "(12):\nD-012 Number 11\n" in reply and "… and 2 more, on the Decisions page" in reply


async def test_a_long_decision_comes_in_messages_telegram_takes(bot, apx, log):  # noqa: F811
    await log("one " * 1200, "two " * 1200)
    pieces = (await send(bot, "/decide APX D-1")).split("\n---\n")
    assert len(pieces) > 1 and all(len(piece) <= 4096 for piece in pieces)
    assert " ".join(pieces).count("one") == 1200 and " ".join(pieces).count("two") == 1200


@pytest.mark.parametrize("text, expected", [
    ("APX decisions", Understood(RUN, "/decide APX")),
    ("what did we decide on APX?", Understood(RUN, "/decide APX")),
    ("show me the decisions for apx", Understood(RUN, "/decide APX")),
    ("log a decision for APX: use SQLite because it is quick",
     Understood(ASK, "/decide APX use SQLite because it is quick")),
    ("new decision for APX: use SQLite because it is quick",
     Understood(ASK, "/decide APX use SQLite because it is quick")),
    ("we decided on APX to use SQLite because it is quick.",
     Understood(ASK, "/decide APX use SQLite because it is quick"))])
def test_decisions_in_plain_words(text, expected):
    assert plain.understand(text, frozenset({"APX"}), frozenset({"decide"})) == expected


def test_plain_words_without_a_reason_or_a_project_are_asked_back():
    def understood(text):
        return plain.understand(text, frozenset({"APX"}), frozenset({"decide"}))
    for text in ("log a decision for APX: use SQLite", "log a decision: use SQLite"):
        assert understood(text).kind == UNCLEAR and understood(text).reply.startswith("Why?")
    for text in ("new decision: use SQLite because it is quick", "log a decision: use SQLite because it is quick"):
        asked = understood(text)
        assert asked.needs_key == "/decide {key} use SQLite because it is quick"
    assert "Which project is the decision for?" in asked.reply
    for chat in ("make a decision for me: pizza or sushi", "take a decision because I can't",
                 "make a decision for APX: a or b"):
        assert understood(chat) is None


@pytest.mark.parametrize("command, expected", [
    ("/decide APX", Understood(RUN, "/decide APX")), ("/decide", Understood(RUN, "/decide")),
    ("/decide APX a because b", Understood(ASK, "/decide APX a because b")),
    ("/decide apx d-12", Understood(RUN, "/decide APX d-12")), ("/decide XYZ D-12", None),
    ("/decide APX ? backup drive", Understood(RUN, "/decide APX ? backup drive")),
    ("/decide APX a", None), ("/decide XYZ a because b", None)])
def test_the_models_answer_is_checked(command, expected):
    assert plain.check_command(command, frozenset({"APX"}), frozenset({"decide"})) == expected


# ── The command line, and the migration ───────────────────────────

async def run(capsys, *arguments):
    parsed = []

    def keep(coroutine):
        parsed.append(coroutine)
    from unittest.mock import patch
    with patch.object(journal.asyncio, "run", keep):
        journal.main(list(arguments))
    code = await parsed[0]
    out = capsys.readouterr()
    return code, out.out + out.err


async def test_the_command_line(client, apx, log, capsys):
    await log()
    code, said = await run(capsys, "add", "apx", "Backblaze", "--why", "Drive is full", "--by", "Claude Code",
                           "--option", "A NAS", "--option", "S3", "--instead-of", "D-1", "--date", "2026-12-24",
                           "--reopen", "It costs over $10")
    assert (code, said) == (0, "Logged D-002  2026-12-24  Backblaze\n")
    assert await run(capsys, "list", "APX") == (0, "D-002  2026-12-24  Backblaze\n")
    code, said = await run(capsys, "list", "APX", "drive", "--all")
    assert "(replaced by D-002)" in said and len(said.splitlines()) == 2
    code, said = await run(capsys, "show", "APX", "2")
    assert said.splitlines()[1:] == ["Decided: Backblaze", "Why: Drive is full", "Options: A NAS; S3",
                                     "Reopen if: It costs over $10", "By: Claude Code",
                                     "Takes the place of: D-001"]
    assert await run(capsys, "show", "APX", "D-9") == (1, "There is no decision D-9 on APX.\n")
    assert await run(capsys, "list", "XYZ") == (1, "There is no project XYZ.\n")
    assert await run(capsys, "list", "APX", "nothing") == (0, "No decisions with those words.\n")
    code, said = await run(capsys, "add", "APX", KEY_LIKE, "--why", "x", "--by", "x")
    assert code == 1 and KEY_LIKE not in said


async def test_going_back_fills_in_a_missing_context(db, client, log):
    await log()
    down = alembic("downgrade", "d7a1f3c58e24-1")
    try:
        assert down.returncode == 0, down.stderr
        assert await db.fetchval("select context from decisions") == ""
    finally:
        up = alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr
    from src.db.session import engine
    await engine.dispose()
    assert await db.fetchval("select count(*) from decisions where replaced_by is null") == 1


def test_a_search_says_when_a_decision_was_replaced():
    from src.db.models import Decision
    from src.semantic.sources import SOURCES
    decision = Decision(title="Drive", decision_made="Use Drive", rationale="It is free", replaced_by="D-002")
    text = SOURCES["decision"].read(decision)[2]
    assert text == "No longer stands: D-002 took its place.\n\nUse Drive\n\nIt is free"
    decision.replaced_by = None
    assert SOURCES["decision"].read(decision)[2] == "Use Drive\n\nIt is free"


def test_the_newest_decision_is_the_last_one_decided():
    class Row:
        def __init__(self, day, minutes):
            self.date, self.created_at = day, datetime.now(zone()) + timedelta(minutes=minutes)
    today = datetime.now(zone()).date()
    old, first, second = Row(today - timedelta(days=9), 5), Row(today, 0), Row(today, 1)
    assert sorted([second, old, first], key=journal.newest_first) == [old, first, second]
