"""Startup refuses weak secrets, without printing them."""
import os
import subprocess
import sys

import pytest

from tests.conftest import JWT_SECRET, ROOT


def start(tmp_path, module="src.main", **env):
    """Imports a module in a new process, away from any .env file. None removes a variable."""
    environment = {**os.environ, "PYTHONPATH": str(ROOT), **env}
    environment = {k: v for k, v in environment.items() if v is not None}
    return subprocess.run([sys.executable, "-c", f"import {module}"], cwd=tmp_path, env=environment,
                          capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("secret", [None, "", "short-secret-value", "x" * 31, " " * 40])
@pytest.mark.parametrize("module", ["src.main", "src.telegram_bot.bot"])
def test_weak_jwt_secret_stops_startup(tmp_path, secret, module):
    run = start(tmp_path, module, JWT_SECRET_KEY=secret)
    assert run.returncode != 0
    assert "JWT_SECRET_KEY must be set to at least 32 characters" in run.stderr


@pytest.mark.parametrize("secret", ["x" * 32, JWT_SECRET])
def test_long_enough_jwt_secret_starts(tmp_path, secret):
    run = start(tmp_path, JWT_SECRET_KEY=secret)
    assert run.returncode == 0, run.stderr


@pytest.mark.parametrize("variable", ["JWT_SECRET_KEY", "APEX_INTERNAL_KEY"])
def test_startup_errors_do_not_print_secrets(tmp_path, variable):
    run = start(tmp_path, **{variable: "visible-if-leaked"})
    assert run.returncode != 0 and variable in run.stderr
    output = run.stdout + run.stderr
    for secret in ("visible-if-leaked", os.environ["APEX_SESSION_SECRET"], os.environ["DATABASE_URL"],
                   os.environ["APEX_DASHBOARD_PASSWORD_HASH"]):
        assert secret not in output


def test_unknown_lines_in_the_env_file_do_not_stop_startup(tmp_path):
    """A setting that was removed, or that a newer version needs, may stand in it."""
    (tmp_path / ".env").write_text("NVIDIA_MODEL=no/longer-used\nSOMETHING_NEW=1\n")
    run = start(tmp_path, PYTHON_DOTENV_DISABLED=None)
    assert run.returncode == 0, run.stderr


def test_missing_setting_error_does_not_print_the_others(tmp_path):
    run = start(tmp_path, DATABASE_URL=None)
    assert run.returncode != 0 and "database_url" in run.stderr
    assert JWT_SECRET not in run.stdout + run.stderr


@pytest.mark.parametrize("key", [None, "", "k" * 32])
def test_internal_key_may_be_absent_or_long(tmp_path, key):
    run = start(tmp_path, APEX_INTERNAL_KEY=key)
    assert run.returncode == 0, run.stderr


def test_short_internal_key_stops_startup(tmp_path):
    run = start(tmp_path, APEX_INTERNAL_KEY="k" * 31)
    assert run.returncode != 0 and "APEX_INTERNAL_KEY must be at least 32" in run.stderr


@pytest.mark.parametrize("module", ["src.main", "src.telegram_bot.bot"])
@pytest.mark.parametrize("key", ["\u00e9" * 32, "k" * 40 + "\u2019"])
def test_non_ascii_internal_key_stops_startup(tmp_path, module, key):
    run = start(tmp_path, module, APEX_INTERNAL_KEY=key)
    assert run.returncode != 0
    assert "APEX_INTERNAL_KEY must contain only ASCII characters" in run.stderr
    assert key not in run.stdout + run.stderr


@pytest.mark.parametrize("key", [None, "", "o" * 32])
def test_owner_bot_key_may_be_absent_or_long(tmp_path, key):
    run = start(tmp_path, APEX_OWNER_BOT_KEY=key)
    assert run.returncode == 0, run.stderr


@pytest.mark.parametrize("module", ["src.main", "src.telegram_bot.bot"])
def test_short_or_non_ascii_owner_bot_key_stops_startup(tmp_path, module):
    run = start(tmp_path, module, APEX_OWNER_BOT_KEY="o" * 31)
    assert run.returncode != 0 and "APEX_OWNER_BOT_KEY must be at least 32" in run.stderr
    key = "\u00e9" * 32
    run = start(tmp_path, module, APEX_OWNER_BOT_KEY=key)
    assert run.returncode != 0 and "APEX_OWNER_BOT_KEY must contain only ASCII" in run.stderr
    assert key not in run.stdout + run.stderr


@pytest.mark.parametrize("other", ["APEX_INTERNAL_KEY", "TELEGRAM_BOT_TOKEN", "JWT_SECRET_KEY",
                                   "APEX_SESSION_SECRET", "HERMES_API_KEY", "LITELLM_APEX_KEY",
                                   "GITHUB_TOKEN", "ANTHROPIC_API_KEY"])
def test_owner_bot_key_must_not_reuse_another_key(tmp_path, other):
    """The shared key, or any other secret, as the owner key would let its holders decide."""
    shared = "s" * 40
    env = {"APEX_OWNER_BOT_KEY": shared, other: shared}
    if other == "JWT_SECRET_KEY":
        env = {"APEX_OWNER_BOT_KEY": os.environ[other]}
    run = start(tmp_path, **env)
    assert run.returncode != 0 and "APEX_OWNER_BOT_KEY must be a new key of its own" in run.stderr
    assert env["APEX_OWNER_BOT_KEY"] not in run.stdout + run.stderr


def test_the_paid_models_key_is_its_own_and_fit_for_a_header():
    from src.config import Settings
    key = "sk-" + "c" * 40
    assert Settings(litellm_claude_key=f" {key} ").litellm_claude_key == key
    assert Settings(litellm_claude_key="").litellm_claude_key == ""
    with pytest.raises(ValueError, match="LITELLM_CLAUDE_KEY must be a new key of its own"):
        Settings(litellm_claude_key=key, litellm_apex_key=key)
    for bad in (" " * 40, "sk-short", key + "\n" + key):
        with pytest.raises(ValueError, match="LITELLM_CLAUDE_KEY must"):
            Settings(litellm_claude_key=bad)


@pytest.mark.parametrize("variable", ["APEX_INTERNAL_KEY", "APEX_OWNER_BOT_KEY"])
def test_a_key_with_a_control_character_stops_startup(tmp_path, variable):
    key = "k" * 20 + "\x01" + "k" * 20
    run = start(tmp_path, **{variable: key})
    assert run.returncode != 0 and f"{variable} must not contain control characters" in run.stderr
    assert key not in run.stdout + run.stderr


def test_outer_spaces_are_dropped_from_the_owner_key():
    from src.config import Settings
    assert Settings(apex_owner_bot_key="  " + "o" * 40 + " ").apex_owner_bot_key == "o" * 40


@pytest.mark.parametrize("variable", ["APEX_INTERNAL_KEY", "APEX_OWNER_BOT_KEY"])
def test_a_key_of_only_spaces_stops_startup_instead_of_turning_it_off(tmp_path, variable):
    run = start(tmp_path, **{variable: " " * 40})
    assert run.returncode != 0 and f"{variable} must be at least 32" in run.stderr


@pytest.mark.parametrize("name", ["apex_connector_read_key", "apex_connector_propose_key"])
def test_the_connectors_keys_are_their_own(name):
    from src.config import Settings
    key = "c" * 40
    assert getattr(Settings(**{name: f" {key} "}), name) == key
    assert Settings().apex_connector_read_key == Settings().apex_connector_propose_key == ""
    with pytest.raises(ValueError, match="at least 32 characters"):
        Settings(**{name: "short"})
    other = {"apex_connector_read_key", "apex_connector_propose_key"} - {name}
    for taken in (*other, "telegram_bot_token", "apex_internal_key", "apex_owner_bot_key", "apex_claude_otel_key"):
        with pytest.raises(ValueError, match="must be a new key of its own"):
            Settings(**{name: key, taken: key})


def test_what_the_connector_needs_for_the_web():
    """A wrong setting keeps the web out. It never keeps APEX from starting."""
    from src.config import Settings
    assert len(Settings().connector_web_problems) == 4
    good = {"apex_connector_web_host": " https://Claude.Example.com/ ",
            "apex_connector_web_team": "https://my-team.cloudflareaccess.com", "apex_connector_web_aud": "A1" * 32,
            "apex_connector_web_email": "Me@Example.com"}
    settings = Settings(**good)
    assert settings.connector_web_problems == []
    assert [getattr(settings, name) for name in good] == [
        "claude.example.com", "my-team.cloudflareaccess.com", "A1" * 32, "me@example.com"]
    for name, wrong in (("host", "localhost"), ("host", "claude.example.com/mcp"), ("host", "claude.example.com:8160"),
                        ("host", "*.example.com"), ("team", "my-team"), ("team", "evil.com"),
                        ("team", "evil.com/x.cloudflareaccess.com"), ("team", "a.b.cloudflareaccess.com"),
                        ("team", "http://my-team.cloudflareaccess.com"), ("aud", "a1"), ("aud", "g1" * 32),
                        ("email", "me"), ("email", "me@example.com,you@example.com"), ("email", "*@example.com")):
        (problem,) = Settings(**{**good, f"apex_connector_web_{name}": wrong}).connector_web_problems
        assert problem.startswith(f"APEX_CONNECTOR_WEB_{name.upper()} must look like") and wrong not in problem


def test_projects_the_connector_leaves_out():
    from src.config import Settings
    assert Settings().connector_left_out == ["VLF", "BAT"]
    assert Settings(apex_connector_leave_out=" vlf , ,DCL").connector_left_out == ["VLF", "DCL"]
    assert Settings(apex_connector_leave_out="").connector_left_out == []
    with pytest.raises(ValueError, match="APEX_CONNECTOR_LEAVE_OUT must be project keys"):
        Settings(apex_connector_leave_out="VLF;BAT")
