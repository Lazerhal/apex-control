"""Alembic's database URL: DATABASE_URL from the environment, else the app settings."""
import os

import pytest
from pydantic import ValidationError

from src import config
from tests.conftest import alembic


class FakeSettings:
    database_url = "postgresql+asyncpg://apex:pw%40x@db.example:5432/apex"


def test_environment_url_wins(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://env:pw@127.0.0.1:5432/apex")
    monkeypatch.setattr(config, "get_settings", lambda: FakeSettings())
    assert config.migration_database_url() == "postgresql://env:pw@127.0.0.1:5432/apex"


def test_environment_asyncpg_url_made_sync(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://env:pw@127.0.0.1:5432/apex")
    assert config.migration_database_url() == "postgresql://env:pw@127.0.0.1:5432/apex"


def test_falls_back_to_settings_without_environment_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(config, "get_settings", lambda: FakeSettings())
    assert config.migration_database_url() == "postgresql://apex:pw%40x@db.example:5432/apex"


def test_empty_environment_url_falls_back(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setattr(config, "get_settings", lambda: FakeSettings())
    assert config.migration_database_url() == "postgresql://apex:pw%40x@db.example:5432/apex"


@pytest.fixture
def dotenv(monkeypatch, tmp_path):
    """Real Settings, reading only a .env made for the test (conftest turns the real one off)."""
    path = tmp_path / ".env"
    path.write_text("DATABASE_URL=postgresql+asyncpg://dotenv:pw@db.example:5432/apex\n"
                    f"APEX_INTERNAL_KEY={'k' * 40}\n")
    monkeypatch.setitem(config.Settings.model_config, "env_file", str(path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(config, "get_settings", config.Settings)


@pytest.mark.parametrize("name", ["DATABASE_URL", "database_url"])
def test_empty_environment_url_falls_back_to_dotenv(dotenv, monkeypatch, name):
    monkeypatch.setenv(name, "")
    assert config.Settings().database_url == "postgresql+asyncpg://dotenv:pw@db.example:5432/apex"
    assert config.migration_database_url() == "postgresql://dotenv:pw@db.example:5432/apex"


def test_environment_url_wins_over_dotenv(dotenv, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://env:pw@127.0.0.1:5432/apex")
    assert config.Settings().database_url == "postgresql+asyncpg://env:pw@127.0.0.1:5432/apex"


def test_other_empty_environment_values_still_win_over_dotenv(dotenv, monkeypatch):
    monkeypatch.setenv("APEX_INTERNAL_KEY", "")  # empty turns bot auth off
    assert config.Settings().apex_internal_key == ""


def test_empty_environment_url_without_dotenv_is_a_clear_error(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "")
    with pytest.raises(ValidationError, match="database_url\n  Field required"):
        config.Settings()


def test_alembic_runs_without_database_url_in_environment(database):
    """The deploy case: no DATABASE_URL in os.environ, but the settings still have the URL
    (pydantic-settings matches names case-insensitively, os.environ does not)."""
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    env["database_url"] = database.replace("postgresql://", "postgresql+asyncpg://", 1)
    result = alembic("current", env=env)
    assert result.returncode == 0, result.stderr
    assert "(head)" in result.stdout
