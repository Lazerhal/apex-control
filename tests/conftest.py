"""Test setup: a throwaway Postgres 16, migrated with `alembic upgrade head`.

By default a Docker container is started and removed again. Set TEST_DATABASE_URL to use an
empty database that already exists (CI uses a service container).
"""
import asyncio
import contextlib
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest

from tests.db_guard import UnsafeDatabaseError, check_database_is_empty, check_database_url
# --shard=N/M for CI's parallel jobs; pytest finds hooks by name in this module
from tests.sharding import (  # noqa: F401
    pytest_addoption, pytest_collection_modifyitems, pytest_report_header,
)

ROOT = Path(__file__).resolve().parent.parent
USERNAME, PASSWORD = "tester", "correct-test-password"
JWT_SECRET = "test-jwt-secret-0123456789-abcdefghij"
INTERNAL_KEY = "test-internal-key-0123456789-abcdefgh"
OWNER_BOT_KEY = "test-owner-bot-key-0123456789-abcdefgh"
MORPHEUS_KEY = "test-morpheus-key-0123456789-abcdefghi"
TELEGRAM_TOKEN = "test-telegram-token-0123456789-abcdefgh"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ── Environment: must be settled before anything imports src ──────

try:
    # A URL already in the environment is checked even though DATABASE_URL gets replaced
    for _name in ("DATABASE_URL", "TEST_DATABASE_URL"):
        if os.environ.get(_name):
            check_database_url(os.environ[_name])
except UnsafeDatabaseError as e:
    pytest.exit(str(e), returncode=4)

EXTERNAL_URL = os.environ.get("TEST_DATABASE_URL")
CONTAINER_PORT = None if EXTERNAL_URL else _free_port()
CONTAINER = None if EXTERNAL_URL else f"apex-test-pg-{uuid.uuid4().hex[:8]}"
DATABASE_URL = check_database_url(
    EXTERNAL_URL or f"postgresql://postgres:test@127.0.0.1:{CONTAINER_PORT}/apex_test"
).replace("postgresql+asyncpg://", "postgresql://", 1)  # psycopg2 and asyncpg need this form

from passlib.context import CryptContext  # noqa: E402
from src.config import Settings  # noqa: E402

from src import outside_check  # noqa: E402

# Never this PC's own outside check: a test's shutdown would silence the real one
outside_check.CONFIG = Path("/nonexistent/outside-check.json")
# Never read .env: not the app's settings, and not Alembic's load_dotenv()
Settings.model_config["env_file"] = None
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
for _key in list(os.environ):
    # Drop real settings and libpq overrides inherited from the shell
    if _key.lower() in Settings.model_fields or _key.startswith("PG"):
        del os.environ[_key]
os.environ.update(
    DATABASE_URL=DATABASE_URL,
    APEX_SESSION_SECRET="test-session-secret",
    JWT_SECRET_KEY=JWT_SECRET,
    APEX_INTERNAL_KEY=INTERNAL_KEY,
    APEX_OWNER_BOT_KEY=OWNER_BOT_KEY,
    APEX_MORPHEUS_KEY=MORPHEUS_KEY,
    APEX_DASHBOARD_USERNAME=USERNAME,
    APEX_DASHBOARD_PASSWORD_HASH=CryptContext(schemes=["bcrypt"]).hash(PASSWORD),
    TELEGRAM_BOT_TOKEN=TELEGRAM_TOKEN,
    TELEGRAM_OWNER_CHAT_ID="1",
    VENTURES_SHOP_FILE=os.path.join(tempfile.gettempdir(), f"apex-test-{uuid.uuid4().hex}", "shop.json"),
    SCRIBE_DOCS_DIR=tempfile.mkdtemp(prefix="apex-test-docs-"),  # never the real documents
    IMAGES_DIR=tempfile.mkdtemp(prefix="apex-test-images-"),  # never the real images
    SCAFFOLD_DIR=tempfile.mkdtemp(prefix="apex-test-repos-"),  # nor the real repos
    SCAFFOLD_TEMPLATES_DIR="/nonexistent/apex-project-templates",
    DEBUG="false",
    ENVIRONMENT="test",
)

import asyncpg  # noqa: E402
import httpx  # noqa: E402
import psycopg2  # noqa: E402
import uvicorn  # noqa: E402


# ── Database ──────────────────────────────────────────────────────

def _connect_when_ready(timeout: float = 60):
    deadline = time.monotonic() + timeout
    while True:
        try:
            return psycopg2.connect(DATABASE_URL, connect_timeout=3)
        except psycopg2.OperationalError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)


def psql(script: Path, **variables: str) -> subprocess.CompletedProcess:
    """Runs a SQL script with psql: the local one, or the one in the test container."""
    options = [item for name, value in variables.items() for item in ("-v", f"{name}={value}")]
    if shutil.which("psql"):
        command = ["psql", "-X", DATABASE_URL, *options]
    else:
        assert CONTAINER, "psql is needed when TEST_DATABASE_URL is set"
        command = ["docker", "exec", "-i", CONTAINER,
                   "psql", "-X", "-U", "postgres", "-d", "apex_test", *options]
    return subprocess.run(command, input=script.read_text(), capture_output=True, text=True,
                          timeout=60)


def alembic(*args: str, url: str = DATABASE_URL, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=ROOT, capture_output=True, text=True,
        env=env if env is not None else {**os.environ, "DATABASE_URL": url},
    )


@pytest.fixture(scope="session", autouse=True)
def database():
    if CONTAINER:
        subprocess.run(
            ["docker", "run", "-d", "--rm", "--name", CONTAINER,
             "-e", "POSTGRES_PASSWORD=test", "-e", "POSTGRES_DB=apex_test",
             "-p", f"127.0.0.1:{CONTAINER_PORT}:5432", "pgvector/pgvector:pg16"],
            check=True, capture_output=True, text=True,
        )
    try:
        with contextlib.closing(_connect_when_ready()) as conn, conn.cursor() as cur:
            cur.execute("select count(*) from pg_tables "
                        "where schemaname not in ('pg_catalog', 'information_schema')")
            try:
                check_database_is_empty(cur.fetchone()[0])
            except UnsafeDatabaseError as e:
                pytest.exit(str(e), returncode=4)
            assert conn.server_version // 10000 == 16, "tests expect Postgres 16"
        result = alembic("upgrade", "head")
        assert result.returncode == 0, result.stderr
        yield DATABASE_URL
    finally:
        if CONTAINER:
            subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True)
        shutil.rmtree(os.environ["SCRIBE_DOCS_DIR"], ignore_errors=True)
        shutil.rmtree(Path(os.environ["VENTURES_SHOP_FILE"]).parent, ignore_errors=True)
        shutil.rmtree(os.environ["IMAGES_DIR"], ignore_errors=True)


@pytest.fixture
async def db(database):
    conn = await asyncpg.connect(database)
    yield conn
    await conn.close()


@pytest.fixture(autouse=True)
async def clean_tables(db):
    from src.db.base import Base
    import src.db.models  # noqa: F401
    tables = ", ".join(f'"{name}"' for name in Base.metadata.tables)
    await db.execute(f"truncate {tables} cascade")


@pytest.fixture(scope="session", autouse=True)
async def dispose_engine(database):
    yield
    from src.db.session import engine
    await engine.dispose()


# ── API clients ───────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def fresh_gpu_broker():
    """Each test gets a new GPU broker: no queue, and no holds remembered from another test."""
    from src import gpu_broker
    real = gpu_broker.make_probe

    class NoCard:
        """No nvidia-smi and no Ollama here: the memory check is left out, never waited on."""
        async def read(self):
            return gpu_broker.VramReading(free_bytes=None, total_bytes=None, loaded=None)
    gpu_broker.make_probe = NoCard
    gpu_broker.reset_broker()
    yield
    gpu_broker.make_probe = real
    gpu_broker.reset_broker()


@pytest.fixture(autouse=True)
def forget_failed_logins():
    from src.rate_limit import login_limiter
    login_limiter.reset()

@pytest.fixture
def app():
    from src.main import app
    return app


@pytest.fixture
async def anon(app):
    """Client without credentials. Unhandled errors come back as 500, as in production."""
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://test") as client:
        yield client


@pytest.fixture
def token():
    from src.auth import create_access_token
    return create_access_token({"sub": USERNAME, "type": "dashboard"})


@pytest.fixture
async def client(app, token):
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://test",
                                 headers={"Authorization": f"Bearer {token}"}) as client:
        yield client


@pytest.fixture
async def project(client):
    res = await client.post("/api/projects", json={"name": "demo", "type": "saas"})
    assert res.status_code == 201, res.text
    return res.json()


@pytest.fixture
def events_unavailable(db):
    """Context manager that makes every event write and read fail."""
    @contextlib.asynccontextmanager
    async def broken():
        await db.execute("alter table events rename to events_hidden")
        try:
            yield
        finally:
            await db.execute("alter table events_hidden rename to events")
    return broken


# ── A real server, for streams ────────────────────────────────────

class _Server(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self):
        yield  # leave Ctrl+C to pytest


@pytest.fixture
async def server(app):
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None,
                            lifespan="off", timeout_graceful_shutdown=2)
    instance = _Server(config)
    task = asyncio.create_task(instance.serve())
    while not instance.started:
        assert not task.done(), "test server failed to start"
        await asyncio.sleep(0.01)
    port = instance.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    instance.should_exit = True
    await task
