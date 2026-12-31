"""Semantic search, with real pgvector and a stand-in for the embedding model: it counts words, so
texts that share words are close."""
import json
import re
import uuid
import zlib

import httpx
import pytest

from src.config import get_settings
from src.llm import EmbeddingModel, ProviderError
from src.scheduler.jobs import SKIPPED
from src.semantic import __main__ as cli
from src.semantic import index as index_module
from src.semantic.embedder import DIMENSIONS, MAX_CHARS, MAX_PIECES, Embedder, pieces
from src.semantic.index import (
    NotSetUpError, SemanticError, require_pgvector, run_job, update_index,
)
from src.semantic.search import closest, similar_items
from src.semantic.sources import KINDS

MODEL = "qwen3-embedding:0.6b"


async def search_text(session, embedder, question, **filters):
    return await closest(session, await embedder.question(question), embedder.model, **filters)


def vector(text: str) -> list[float]:
    counts = [0.0] * DIMENSIONS
    for word in re.findall(r"[a-z]{4,}", text.lower().split("query:")[-1]):
        counts[zlib.crc32(word.encode()) % DIMENSIONS] += 1
    return counts if any(counts) else [1e-3] * DIMENSIONS


class FakeModel:
    """LiteLLM's embeddings route. refuse: texts holding this get a 500."""
    def __init__(self):
        self.calls, self.refuse = [], None

    def __call__(self, request):
        texts = json.loads(request.content)["input"]
        self.calls.append(texts)
        if self.refuse is not None and any(self.refuse in t for t in texts):
            return httpx.Response(500)
        return httpx.Response(200, json={
            "data": [{"index": i, "embedding": vector(t)} for i, t in enumerate(texts)],
            "usage": {"prompt_tokens": 1}})

    @property
    def texts(self):
        return [t for call in self.calls for t in call]


@pytest.fixture
def model():
    return FakeModel()


@pytest.fixture
def embedder(model):
    return Embedder(EmbeddingModel("embed", "sk-key", httpx.MockTransport(model),
                                   gpu_stop_on_hold=True))


@pytest.fixture
async def session():
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        yield session


async def make_project(client, key, name="demo", **fields):
    res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key,
                                                   **fields})
    assert res.status_code == 201, res.text
    return uuid.UUID(res.json()["id"])


async def add_finding(db, project_id, title, rationale="because", status="new"):
    return await db.fetchval(
        "insert into recommendations (id, project_id, type, severity, title, rationale, status) "
        "values (gen_random_uuid(), $1, 'bug', 'low', $2, $3, $4) returning id",
        project_id, title, rationale, status)


async def add_note(db, project_id, content):
    return await db.fetchval("insert into notes (id, project_id, content) values "
                             "(gen_random_uuid(), $1, $2) returning id", project_id, content)


# ── What is indexed ───────────────────────────────────────────────

async def test_every_kind_is_indexed(client, db, session, embedder):
    pid = await make_project(client, "AAA", "Garden planner")
    values = {
        "asset": ("reusable_assets", "name, type, description, source_project_id, tags",
                  "'Login form', 'component', 'Signs people in', $1, '{auth}'"),
        "idea": ("ideas", "title, raw_description", "'Compost timer', 'Remind me'"),
        "task": ("tasks", "project_id, title, priority, type", "$1, 'Water beds', 'low', 'bug'"),
        "decision": ("decisions", "project_id, title, context, decision_made, rationale",
                     "$1, 'Use drip', 'c', 'd', 'r'"),
        "issue": ("known_issues", "project_id, description, severity, type",
                  "$1, 'Leaky hose', 'low', 'bug'"),
        "risk": ("risks", "project_id, title, description, likelihood, impact, mitigation",
                 "$1, 'Frost', 'd', 'low', 'low', 'm'"),
        "scout": ("scout_reports", "project_id, question, provider_used, model, answer, requested_by",
                  "$1, 'Best mulch', 'local', 'm', 'Straw', 'x'"),
    }
    for table, columns, row in values.values():
        args = [pid] if "$1" in row else []
        await db.execute(f"insert into {table} (id, {columns}) values (gen_random_uuid(), {row})",
                         *args)
    await add_finding(db, pid, "Slow page")
    await add_note(db, pid, "Ask about seeds\nand soil")

    outcome = await update_index(embedder)
    assert (outcome.items, outcome.indexed, outcome.failed, outcome.left) == (10, 10, 0, 0)
    found = {r["kind"]: r["title"] for r in await db.fetch("select * from semantic_chunks")}
    assert found == {"project": "Garden planner", "asset": "Login form", "idea": "Compost timer",
                     "task": "Water beds", "decision": "Use drip", "issue": "Leaky hose",
                     "risk": "Frost", "scout": "Best mulch", "finding": "Slow page",
                     "note": "Ask about seeds"}
    assert found.keys() == set(KINDS)
    assert await db.fetchval("select content from semantic_chunks where kind = 'asset'") == (
        "Signs people in\n\nType: component\n\nTags: auth")


async def test_left_out(client, db, embedder, model):
    """A private Scout report, and what belongs to a deleted project or was deleted itself."""
    kept, gone = await make_project(client, "AAA"), await make_project(client, "BBB", "Deleted one")
    await add_note(db, gone, "of the deleted project")
    await db.execute("update projects set deleted_at = now() where id = $1", gone)
    await db.execute("insert into ideas (id, title, raw_description, deleted_at) values "
                     "(gen_random_uuid(), 'dropped idea', 'x', now())")
    await db.execute("insert into scout_reports (id, project_id, question, provider_used, model, "
                     "answer, requested_by, sensitive) values "
                     "(gen_random_uuid(), $1, 'private question', 'local', 'm', 'a', 'x', true)", kept)
    assert (await update_index(embedder)).items == 1
    assert "private" not in str(model.texts) and "deleted" not in str(model.texts).lower()


async def test_what_outlives_its_project_stays_without_it(client, db, session, embedder):
    """Ideas, registry entries and Scout reports of a deleted project, as on their own pages."""
    gone = await make_project(client, "BBB", "Gone")
    await db.execute("insert into ideas (id, title, raw_description, promoted_to_project_id) "
                     "values (gen_random_uuid(), 'an idea', 'x', $1)", gone)
    await db.execute("insert into reusable_assets (id, name, type, description, "
                     "source_project_id) values (gen_random_uuid(), 'an asset', 'code', 'x', $1)",
                     gone)
    await db.execute("insert into scout_reports (id, project_id, question, provider_used, model, "
                     "answer, requested_by) values (gen_random_uuid(), $1, 'a question', 'local', "
                     "'m', 'a', 'x')", gone)
    await add_note(db, gone, "goes with it")
    await update_index(embedder)

    async def found(**filters):
        return {(h.kind, h.project_id)
                for h in await search_text(session, embedder, "anything", **filters)}
    assert await found() == {(kind, gone) for kind in ("project", "idea", "asset", "scout", "note")}
    await db.execute("update projects set deleted_at = now() where id = $1", gone)
    # The search knows it at once, the index after its next run
    assert await found() == {("idea", None), ("asset", None), ("scout", None)}
    assert await found(project_id=gone) == set()
    assert await found(not_project_id=gone) == {("idea", None), ("asset", None), ("scout", None)}
    outcome = await update_index(embedder)
    assert (outcome.indexed, outcome.removed) == (3, 2)
    assert await found() == {("idea", None), ("asset", None), ("scout", None)}
    await db.execute("update ideas set deleted_at = now()")
    assert await found() == {("asset", None), ("scout", None)}


async def test_a_long_scout_question_is_searched_whole(client, db, session, embedder):
    question = "What should " + "we compare here " * 25 + "about greenhouses?"
    await db.execute("insert into scout_reports (id, question, provider_used, model, answer, "
                     "requested_by) values (gen_random_uuid(), $1, 'local', 'm', 'Glass', 'x')",
                     question)
    await update_index(embedder)
    (hit,) = await search_text(session, embedder, "greenhouses", min_score=0.01)
    assert len(hit.title) <= 300 and hit.content == f"{question}\n\nGlass"


async def test_only_what_changed_is_sent_again(client, db, embedder, model):
    pid = await make_project(client, "AAA")
    note = await add_note(db, pid, "first words")
    other = await add_note(db, pid, "second words")
    assert (await update_index(embedder)).indexed == 3
    model.calls.clear()
    outcome = await update_index(embedder)
    assert (outcome.indexed, outcome.removed, model.calls) == (0, 0, [])

    await db.execute("update notes set content = 'changed words' where id = $1", note)
    await db.execute("delete from notes where id = $1", other)
    outcome = await update_index(embedder)
    assert (outcome.indexed, outcome.removed) == (1, 1)
    assert model.texts == ["changed words"]
    assert {r[0] for r in await db.fetch("select content from semantic_chunks "
                                         "where kind = 'note'")} == {"changed words"}


async def test_a_findings_new_numbers_alone_are_not_sent_again(client, db, embedder, model):
    pid = await make_project(client, "AAA")
    finding = await add_finding(db, pid, "TypeError in cart", "12 events in 24 hours")
    await update_index(embedder)
    model.calls.clear()
    await db.execute("update recommendations set rationale = '1,840 events in 24 hours' "
                     "where id = $1", finding)
    assert (await update_index(embedder)).indexed == 0
    # In the title they say what it is about
    await db.execute("update recommendations set title = 'HTTP 404 in cart' where id = $1", finding)
    assert (await update_index(embedder)).indexed == 1
    await db.execute("update recommendations set title = 'HTTP 500 in cart' where id = $1", finding)
    assert (await update_index(embedder)).indexed == 1
    model.calls.clear()
    await db.execute("update recommendations set rationale = 'Quiet: 0 events' where id = $1",
                     finding)
    assert (await update_index(embedder)).indexed == 1
    assert model.texts == ["HTTP 500 in cart\n\nQuiet: 0 events"]


async def test_another_model_indexes_everything_again(client, db, embedder, monkeypatch):
    await make_project(client, "AAA")
    await update_index(embedder)
    monkeypatch.setattr(embedder.llm, "model", "newer")
    assert (await update_index(embedder)).indexed == 1
    assert [r[0] for r in await db.fetch("select model from semantic_chunks")] == ["newer"]


async def test_a_long_item_is_found_by_any_part(client, db, session, embedder):
    pid = await make_project(client, "AAA")
    filler = "ordinary filler sentence. " * 200
    note = await add_note(db, pid, f"Meeting\n\n{filler}\n\nbicycle warranty paperwork\n\n{filler}")
    await add_note(db, pid, "bread recipe")
    await update_index(embedder)
    assert await db.fetchval("select count(*) from semantic_chunks where item_id = $1", note) > 3
    hits = await search_text(session, embedder, "bicycle warranty", kinds=["note"])
    assert [h.item_id for h in hits].count(note) == 1 and hits[0].item_id == note
    assert "bicycle warranty" in hits[0].content

    # Made shorter: no old piece stays behind
    await db.execute("update notes set content = 'short now' where id = $1", note)
    await update_index(embedder)
    assert await db.fetchval("select count(*) from semantic_chunks where item_id = $1", note) == 1


@pytest.mark.parametrize("text", [
    "word " * 3_000, "x" * 9_000, "a paragraph\n\n" * 600, "One. Two. " * 900, "é" * 5_000])
def test_pieces_hold_the_whole_text(text):
    cut = pieces(text)
    assert all(0 < len(p) <= MAX_CHARS for p in cut)
    assert re.sub(r"\s", "", "".join(cut)) == re.sub(r"\s", "", text)


def test_pieces_have_an_end():
    assert pieces("") == pieces(" \n ") == [""]
    assert len(pieces("word " * 100_000)) == MAX_PIECES


# ── When the model or the GPU gives nothing ───────────────────────

async def test_one_odd_item_does_not_keep_the_others_out(client, db, embedder, model):
    pid = await make_project(client, "AAA")
    for text in ("good one", "poison", "good two", "good three"):
        await add_note(db, pid, text)
    model.refuse = "poison"
    outcome = await update_index(embedder)
    assert (outcome.indexed, outcome.failed, outcome.left) == (4, 1, 0)
    assert outcome.error == "embed returned 500"
    model.refuse = None
    assert (await update_index(embedder)).indexed == 1


async def test_the_error_is_the_failed_items_own(client, db, embedder, monkeypatch):
    """Not that of a later batch whose items all worked out one by one."""
    pid = await make_project(client, "AAA")
    await db.execute("insert into notes (id, project_id, content) values ($1, $2, 'poison')",
                     uuid.UUID(int=0), pid)
    for n in range(40):
        await add_note(db, pid, f"note {n}")
    real, later = embedder.texts, []

    async def texts(batch):
        if any("poison" in text for text in batch):
            raise ProviderError("the poison")
        if len(batch) > 1 and not later:
            later.append(batch)
            raise ProviderError("a passing one")
        return await real(batch)
    monkeypatch.setattr(embedder, "texts", texts)
    outcome = await update_index(embedder)
    assert later and (outcome.indexed, outcome.failed, outcome.left) == (41, 1, 0)
    assert outcome.error == "the poison"


async def test_gives_up_when_the_model_is_down(client, db, embedder, model):
    pid = await make_project(client, "AAA")
    for n in range(100):
        await add_note(db, pid, f"note {n}")
    model.refuse = ""
    outcome = await update_index(embedder)
    assert (outcome.indexed, outcome.failed, outcome.left) == (0, 3, 98)
    # A batch, three single items and the plain text
    assert outcome.stopped == "embed returned 500" and len(model.calls) == 5


async def test_odd_items_at_the_front_do_not_block_the_rest_for_good(client, db, embedder, model):
    """They are never stored, so they come first in every run."""
    pid = await make_project(client, "AAA")
    for n in range(8):
        await db.execute("insert into notes (id, project_id, content) values ($1, $2, 'poison')",
                         uuid.UUID(int=n), pid)
    good = await add_note(db, pid, "good one")
    model.refuse = "poison"
    outcome = await update_index(embedder)
    assert (outcome.indexed, outcome.failed, outcome.left, outcome.stopped) == (2, 8, 0, None)
    assert await db.fetchval("select count(*) from semantic_chunks where item_id = $1", good) == 1


async def test_a_hold_stops_the_run_and_the_next_goes_on(client, db, embedder, model):
    pid = await make_project(client, "AAA")
    await add_note(db, pid, "a note")
    await db.execute("insert into gpu_presence (source, level, until) "
                     "values ('manual', 'in_use', now() + interval '1 hour')")
    outcome = await update_index(embedder)
    assert (outcome.indexed, outcome.failed, outcome.left) == (0, 0, 2)
    assert "the PC is in use" in outcome.stopped and model.calls == []
    await db.execute("delete from gpu_presence")
    from src.gpu_broker import get_broker
    get_broker().forget_hold()
    assert (await update_index(embedder)).indexed == 2


async def test_a_project_removed_meanwhile_is_left_out(client, db, embedder, monkeypatch):
    kept, gone = await make_project(client, "AAA"), await make_project(client, "BBB", "Gone")
    await add_note(db, gone, "its note")
    real = embedder.texts

    async def slow(texts):
        await db.execute("delete from projects where id = $1", gone)
        return await real(texts)
    monkeypatch.setattr(embedder, "texts", slow)
    outcome = await update_index(embedder)
    assert (outcome.indexed, outcome.left) == (1, 2)
    (row,) = await db.fetch("select item_id, embedding from semantic_chunks")
    assert row["item_id"] == kept
    assert list(row["embedding"]) == vector("demo")  # its own vector, not a skipped item's


async def test_one_run_at_a_time(client, db, embedder):
    async with db.transaction():
        await db.execute("select pg_advisory_xact_lock(hashtext('apex.semantic_index'))")
        with pytest.raises(SemanticError, match="another index run"):
            await update_index(embedder)
    await update_index(embedder)


# ── pgvector ──────────────────────────────────────────────────────

@pytest.fixture
async def no_extension(db):
    await db.execute("drop extension if exists vector")


@pytest.fixture
def no_pgvector(monkeypatch):
    """A Postgres that doesn't have it: the check looks for a name no server knows."""
    real = index_module.text
    monkeypatch.setattr(index_module, "text",
                        lambda sql: real(sql.replace("'vector'", "'no_such_extension'")))


async def test_the_index_adds_the_extension(client, db, session, embedder, no_extension):
    with pytest.raises(NotSetUpError, match="nothing is indexed yet"):
        await search_text(session, embedder, "demo")
    await update_index(embedder)
    assert await db.fetchval("select count(*) from pg_extension where extname = 'vector'") == 1
    assert (await search_text(session, embedder, "demo")) == []


async def test_without_pgvector(client, db, session, embedder, model, no_pgvector, monkeypatch):
    with pytest.raises(NotSetUpError, match="no pgvector"):
        await update_index(embedder)
    with pytest.raises(NotSetUpError, match="no pgvector"):
        await require_pgvector(session)
    assert model.calls == []
    monkeypatch.setattr(Embedder, "for_index", lambda settings: embedder)
    assert await run_job() == SKIPPED  # nothing for the supervisor to report


# ── The search ────────────────────────────────────────────────────

async def test_search_filters_and_order(client, db, session, embedder):
    one, two = await make_project(client, "AAA"), await make_project(client, "BBB")
    exact = await add_finding(db, one, "checkout button broken on mobile")
    close = await add_note(db, two, "checkout button colour")
    await add_note(db, two, "garden compost")
    await update_index(embedder)
    hits = await search_text(session, embedder, "checkout button broken")
    assert [h.item_id for h in hits[:2]] == [exact, close]
    assert 1 > hits[0].score > hits[1].score > hits[2].score
    assert (hits[0].kind, hits[0].project_id) == ("finding", one)

    async def ids(**options):
        return [h.item_id for h in await search_text(session, embedder, "checkout button broken",
                                                     **options)]
    assert await ids(kinds=["note"], limit=1) == [close]
    assert set(await ids(project_id=one)) == {exact, one}
    assert await ids(min_score=hits[0].score) == [exact]
    assert await ids(kinds=[]) == []
    # Deleted since the index ran
    await db.execute("update projects set deleted_at = now() where id = $1", one)
    assert await ids(kinds=["finding", "note"], limit=1) == [close]


async def test_similar_items_across_projects(client, db, session, embedder, model):
    """What cross-project suggestions and de-duplication need, from the stored vectors alone."""
    one, two = await make_project(client, "AAA"), await make_project(client, "BBB")
    first = await add_finding(db, one, "missing stripe webhook retries")
    same = await add_finding(db, one, "stripe webhook retries missing", status="rejected")
    elsewhere = await add_finding(db, two, "webhook retries for stripe")
    await add_finding(db, two, "slow images")
    await update_index(embedder)
    model.calls.clear()
    hits = await similar_items(session, MODEL, "finding", first, kinds=["finding"])
    assert [h.item_id for h in hits[:2]] == [same, elsewhere]
    assert hits[0].score == pytest.approx(1) and first not in [h.item_id for h in hits]
    hits = await similar_items(session, MODEL, "finding", first, not_project_id=one, limit=1)
    assert [h.item_id for h in hits] == [elsewhere]
    assert await similar_items(session, MODEL, "finding", uuid.uuid4()) == []
    assert model.calls == []

    # One about to be made
    vector = await embedder.item("stripe webhook retries missing", "because")
    hits = await closest(session, vector, MODEL, kinds=["finding"], min_score=0.99)
    assert {h.item_id for h in hits} == {first, same}


# ── The API, the job and the commands ─────────────────────────────

@pytest.fixture
def api(app, embedder):
    from src.api.routers.search import get_embedder
    app.dependency_overrides[get_embedder] = lambda: embedder
    yield
    app.dependency_overrides.clear()


async def test_api_search(client, db, embedder, api):
    pid = await make_project(client, "AAA", "Shop")
    note = await add_note(db, pid, "invoice template wording")
    await update_index(embedder)
    res = await client.post("/api/search", json={"query": " invoice wording ", "project": "aaa",
                                                 "kinds": ["note"]})
    assert res.status_code == 200, res.text
    body = res.json()
    (hit,) = body["hits"]
    assert (hit["kind"], hit["id"], hit["title"], hit["excerpt"]) == (
        "note", str(note), "invoice template wording", "invoice template wording")
    assert hit["project"]["key"] == "AAA" and 0.5 < hit["score"] < 1
    assert body["indexed"] == 2 and body["indexed_at"]
    logged = await db.fetchrow("select * from model_runs where task_type = 'semantic.search'")
    assert logged["status"] == "ok" and "invoice" not in str(dict(logged))


@pytest.mark.parametrize("body, status", [
    ({"query": ""}, 422), ({"query": "  "}, 422), ({"query": "x" * 2_001}, 422),
    ({"query": "a\x00b"}, 422), ({"query": "a", "limit": 51}, 422),
    ({"query": "a", "kinds": ["secret"]}, 422), ({"query": "a", "kinds": []}, 422),
    ({"query": "a", "other": 1}, 422), ({"query": "a", "project": "ZZZ"}, 404)])
async def test_api_refuses(client, api, body, status):
    assert (await client.post("/api/search", json=body)).status_code == status


async def test_api_needs_a_sign_in(anon):
    assert (await anon.post("/api/search", json={"query": "a"})).status_code == 401


async def test_api_says_why_it_cannot_search(client, db, embedder, model, api, monkeypatch,
                                             no_extension):
    async def ask():
        res = await client.post("/api/search", json={"query": "a"})
        return res.status_code, res.json()["detail"]
    status, detail = await ask()
    assert status == 503 and "nothing is indexed yet" in detail and model.calls == []
    await update_index(embedder)
    model.refuse = "a"
    assert await ask() == (502, "Search got no answer from the model: embed returned 500")
    await db.execute("insert into gpu_presence (source, level, until) "
                     "values ('manual', 'gaming', now() + interval '1 hour')")
    from src.gpu_broker import get_broker
    get_broker().forget_hold()
    status, detail = await ask()
    assert status == 503 and "Hunter is gaming" in detail
    monkeypatch.setattr(get_settings(), "semantic_search", False)
    assert await ask() == (503, "Semantic search is off (SEMANTIC_SEARCH)")


async def test_the_job(client, db, embedder, model, monkeypatch):
    monkeypatch.setattr(Embedder, "for_index", lambda settings: embedder)
    await make_project(client, "AAA")
    monkeypatch.setattr(get_settings(), "semantic_search", False)
    assert await run_job() == SKIPPED and model.calls == []
    monkeypatch.setattr(get_settings(), "semantic_search", True)
    model.refuse = "demo"
    with pytest.raises(SemanticError, match=r"1 item\(s\) could not be indexed: embed returned 500"):
        await run_job()
    model.refuse = None
    assert await run_job() is None
    assert await db.fetchval("select count(*) from semantic_chunks") == 1


async def test_the_commands(client, db, embedder, model, monkeypatch, capsys, no_extension):
    monkeypatch.setattr(Embedder, "for_index", lambda settings: embedder)
    monkeypatch.setattr(Embedder, "for_search", lambda settings: embedder)
    pid = await make_project(client, "AAA", "Shop")
    await add_note(db, pid, "invoice wording")
    assert await cli._main(["check"]) == 1
    out = capsys.readouterr().out
    assert f"Model ({MODEL}): ok" in out and "pgvector: nothing is indexed yet" in out
    assert await cli._main(["index"]) == 0
    assert "2 item(s): 2 indexed, 0 removed, 0 failed, 0 left" in capsys.readouterr().out
    assert await cli._main(["check"]) == 0
    assert "Indexed: 2 item(s), the newest at " in capsys.readouterr().out
    assert await cli._main(["search", "invoice", "--kind", "note", "--project", "aaa"]) == 0
    assert re.fullmatch(r"0\.\d\d  note      AAA    invoice wording\n", capsys.readouterr().out)
    assert await cli._main(["search", "invoice", "--project", "zzz"]) == 1
    model.refuse = "invoice"
    assert await cli._main(["search", "invoice"]) == 1
    assert "Failed: embed returned 500" in capsys.readouterr().out
