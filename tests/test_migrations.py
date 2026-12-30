from datetime import datetime, timezone
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import pytest

from tests.conftest import DATABASE_URL, alembic


async def test_upgrade_head_applied(db):
    assert await db.fetchval("select version_num from alembic_version") in alembic("heads").stdout


def test_single_head():
    assert len(alembic("heads").stdout.strip().splitlines()) == 1


async def test_events_trigger_and_indexes_exist(db):
    assert await db.fetchval("select count(*) from pg_trigger where tgname = 'events_notify_insert'") == 1
    indexes = {r[0] for r in await db.fetch("select indexname from pg_indexes where tablename = 'events'")}
    assert {"idx_events_seq", "idx_events_created_seq","idx_events_project_created", "idx_events_kind",
            "idx_events_module_created"} <= indexes
    assert "idx_events_created_at" not in indexes  # (created_at, seq) covers it


async def test_downgrade_to_base_and_upgrade_again(db):
    down = alembic("downgrade", "base")
    try:
        assert down.returncode == 0, down.stderr
        assert await db.fetchval("select to_regclass('events')") is None
    finally:
        up = alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr
    from src.db.session import engine
    await engine.dispose()  # pooled connections must not reuse plans for dropped tables


BEFORE_FORGE = "00ee6ed71560"


async def run_forge_migration(db, projects=(), deleted=(), sources=()):
    """Steps back to before the forge migration, adds rows, and migrates again."""
    down = alembic("downgrade", BEFORE_FORGE)
    try:
        assert down.returncode == 0, down.stderr
        rows = [(name, None) for name in projects] + [
            (name, datetime.now(timezone.utc)) for name in deleted]
        for i, (name, deleted_at) in enumerate(rows):
            await db.execute(
                "insert into projects (id, apex_id, name, type, stage, owner, deleted_at) "
                "values (gen_random_uuid(), $1, $2, 'saas', 'live', 'o', $3)",
                f"APEX-T-{i}", name, deleted_at)
        for source in sources:
            await db.execute("insert into events (id, kind, source) values (gen_random_uuid(), 'k', $1)",
                             source)
    finally:
        up = alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr
    from src.db.session import engine
    await engine.dispose()
    return dict(await db.fetch("select name, key from projects where deleted_at is null"))


# The real projects, written with other cases and spacing
REAL_NAMES = {"Gear Game Daily": "GGD", "diy cut list": "DCL", "VOLTFORGE": "VLF",
              "Batch": "BAT"}


async def test_every_live_project_gets_a_key(db):
    # A deleted VoltForge too: only the live one gets the key
    keys = await run_forge_migration(db, projects=REAL_NAMES, deleted=["VoltForge"])
    assert keys == {**REAL_NAMES, "APEX": "APX"}
    assert None not in keys.values()
    apex = await db.fetchrow("select * from projects where key = 'APX'")
    assert (apex["name"], apex["type"], apex["stage"], apex["github_repo"]) == (
        "APEX", "infrastructure", "active-development", "https://github.com/Lazerhal/apex-control")
    assert (apex["monthly_cost_usd"], apex["deleted_at"]) == (0, None)
    assert await db.fetchval("select count(*) from doc_sync_states where project_id = $1",
                             apex["id"]) == 1


async def test_an_existing_apex_project_is_not_duplicated(db):
    keys = await run_forge_migration(db, projects=["apex control", "GearGameDaily"])
    assert keys == {"apex control": "APX", "GearGameDaily": "GGD"}


async def test_ambiguous_or_unknown_names_get_no_key(db):
    keys = await run_forge_migration(db, projects=["BATCH", "batch", "Unrelated"])
    assert keys == {"BATCH": None, "batch": None, "Unrelated": None, "APEX": "APX"}


async def test_forge_migration_backfills_event_modules(db):
    await run_forge_migration(db, sources=["bot", "api", "forge"])
    modules = dict(await db.fetch("select source, module from events"))
    assert modules == {"bot": "austin", "api": "core", "forge": "core"}


async def test_grok_requests_survive_the_grok_builder_downgrade(db):
    project = await db.fetchval(
        "insert into projects (id, apex_id, name, type, stage, owner, key) values "
        "(gen_random_uuid(), 'APEX-T-1', 'APEX', 'saas', 'live', 'o', 'APX') returning id")
    for number, status in ((1, "merged"), (2, "queued"), (3, "building")):
        await db.execute("insert into change_requests (id, key, number, project_id, requested_by, text, model, status) "
                         "values (gen_random_uuid(), $1, $2, $3, 'x', 'x', 'grok', $4)",
                         f"APX-{number}", number, project, status)
    try:
        down = alembic("downgrade", "e8b3d61f0a27")
        assert down.returncode == 0, down.stderr
        rows = await db.fetch("select model, status from change_requests order by number")
        # Forge Lite must not build what was meant for Grok
        assert [tuple(row) for row in rows] == [("nemotron", "merged"), *[("nemotron", "cancelled")] * 2]
    finally:
        up = alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr


BEFORE_SEQ = "b41d7e2a9c10"


async def test_events_seq_migration_numbers_old_events_oldest_first_and_goes_on_from_there(db):
    down = alembic("downgrade", BEFORE_SEQ)
    try:
        assert down.returncode == 0, down.stderr
        # Inserted out of order, one pair with the same created_at
        for kind, age in (("newest", 1), ("oldest", 30), ("middle", 20), ("also-middle", 20)):
            await db.execute(
                "insert into events (id, kind, source, created_at) "
                "values (gen_random_uuid(), $1, 'api', now() - make_interval(mins => $2))", kind, age)
    finally:
        up = alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr
    from src.db.session import engine
    await engine.dispose()
    old = await db.fetch("select kind, seq from events order by seq")
    assert [r["seq"] for r in old] == [1, 2, 3, 4]
    assert [r["kind"] for r in old][0] == "oldest" and [r["kind"] for r in old][-1] == "newest"
    await db.execute("insert into events (id, kind, source) values (gen_random_uuid(), 'new', 'api')")
    assert await db.fetchval("select seq from events where kind = 'new'") == 5
    assert await db.fetchval("select is_nullable from information_schema.columns "
                             "where table_name = 'events' and column_name = 'seq'") == "NO"


async def test_events_seq_is_dropped_by_the_downgrade(db):
    down = alembic("downgrade", BEFORE_SEQ)
    try:
        assert down.returncode == 0, down.stderr
        assert await db.fetchval("select count(*) from information_schema.columns "
                                 "where table_name = 'events' and column_name = 'seq'") == 0
        assert await db.fetchval("select to_regclass('events_seq_seq')") is None
    finally:
        up = alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr
    from src.db.session import engine
    await engine.dispose()


def with_encoded_password(url: str) -> str:
    """The same URL with the password's first character percent-encoded, byte by byte."""
    parts = urlsplit(url)
    password = unquote(parts.password)
    first = "".join(f"%{byte:02X}" for byte in password[0].encode())
    encoded = first + quote(password[1:], safe="")
    userinfo, host = parts.netloc.rsplit("@", 1)
    result = urlunsplit(parts._replace(netloc=f"{userinfo.split(':', 1)[0]}:{encoded}@{host}"))
    assert encoded in result and unquote(urlsplit(result).password) == password
    return result


def test_migrations_accept_a_percent_encoded_password():
    result = alembic("current", url=with_encoded_password(DATABASE_URL))
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("password,first", [
    ("secret", "%73"), ("\u00e9cret", "%C3%A9"), ("\u20ac%1", "%E2%82%AC"),
    ("\U0001f511k", "%F0%9F%94%91")])
def test_password_encoder_handles_any_first_character(password, first):
    url = f"postgresql://user:{quote(password, safe='')}@127.0.0.1:1/apex_test"
    assert f":{first}" in with_encoded_password(url)


async def test_migrations_accept_a_non_ascii_password(db):
    password = "\u00e9t\u00e9-%@:/\u20ac"
    await db.execute("drop role if exists apex_test_unicode")
    await db.execute(f"create role apex_test_unicode login superuser password '{password}'")
    try:
        parts = urlsplit(DATABASE_URL)
        netloc = f"apex_test_unicode:{quote(password, safe='')}@{parts.netloc.rsplit('@', 1)[1]}"
        result = alembic("current", url=urlunsplit(parts._replace(netloc=netloc)))
        assert result.returncode == 0, result.stderr
    finally:
        await db.execute("drop role apex_test_unicode")
