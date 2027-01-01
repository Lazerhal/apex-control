"""The LiteLLM setup in infra/litellm: what must stay true about it, and its two small scripts."""
import asyncio
import importlib.util
import json
import os
import re
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml

from src.ledger import prices

FOLDER = Path(__file__).resolve().parent.parent / "infra" / "litellm"
COMPOSE = yaml.safe_load((FOLDER / "docker-compose.yml").read_text())
CONFIG = yaml.safe_load((FOLDER / "app" / "config.yaml").read_text())


def load(name):
    spec = importlib.util.spec_from_file_location(f"litellm_{name}", FOLDER / "app" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── The setup ─────────────────────────────────────────────────────

def test_only_reachable_from_this_machine():
    ports = {name: service.get("ports", []) for name, service in COMPOSE["services"].items()}
    assert ports == {"litellm": ["127.0.0.1:4000:4000"], "db": [], "ollama": []}
    for service in COMPOSE["services"].values():
        assert "network_mode" not in service and "privileged" not in service
    assert COMPOSE["networks"]["data"] == COMPOSE["networks"]["local"] == {"internal": True}
    assert COMPOSE["services"]["db"]["networks"] == ["data"]


def test_image_is_pinned_by_digest():
    for name in ("litellm", "ollama"):
        assert re.fullmatch(r"ghcr\.io/berriai/litellm-non_root@sha256:[0-9a-f]{64}",
                            COMPOSE["services"][name]["image"])
    assert re.fullmatch(r"postgres@sha256:[0-9a-f]{64}", COMPOSE["services"]["db"]["image"])


def test_unused_parts_are_off():
    environment = COMPOSE["services"]["litellm"]["environment"]
    for name in ("DISABLE_ADMIN_UI", "NO_DOCS", "NO_REDOC", "NO_OPENAPI",
                 "LITELLM_TELEMETRY_DISABLED", "LITELLM_LOCAL_MODEL_COST_MAP"):
        assert environment[name] == "True"
    assert environment["STORE_MODEL_IN_DB"] == "False"
    general = CONFIG["general_settings"]
    assert general["cancel_on_disconnect"] is True  # an answer nobody waits for leaves the GPU
    assert general["disable_env_credential_login"] is True
    assert general["store_model_in_db"] is general["store_prompts_in_spend_logs"] is False
    assert CONFIG["litellm_settings"]["turn_off_message_logging"] is True


def test_no_secrets_in_the_files():
    for value in COMPOSE["services"]["litellm"]["environment"].values():
        assert "sk-" not in value
    for name in ("LITELLM_MASTER_KEY", "LITELLM_SALT_KEY", "LITELLM_APEX_KEY", "LITELLM_HERMES_KEY",
                 "NVIDIA_API_KEY"):
        assert COMPOSE["services"]["litellm"]["environment"][name].startswith("${" + name + ":?")


def test_private_questions_cannot_leave():
    """A question for the local model must not end up at another one."""
    models = [model["model_name"] for model in CONFIG["model_list"]]
    # Two entries with one name would share its calls
    assert models == ["local", "vision", "agent", "embed", "nemotron", "claude"]
    for model in CONFIG["model_list"][:4]:
        assert model["litellm_params"]["api_base"] == "http://ollama.internal:11434"
    assert "fallbacks" not in json.dumps(CONFIG)
    assert CONFIG["router_settings"]["num_retries"] == 0


# ── The way to Ollama ─────────────────────────────────────────────

@pytest.fixture
def socket_path():
    with tempfile.TemporaryDirectory() as folder:  # tmp_path can be too long for a socket
        yield f"{folder}/o.sock"


async def test_forward_passes_on_both_ways(socket_path):
    async def answer(reader, writer):
        writer.write((await reader.read()).upper())  # reads until the caller has finished
        await writer.drain()
        writer.close()
    async with await asyncio.start_unix_server(answer, socket_path):
        async with await load("forward").serve("127.0.0.1", 0, socket_path) as server:
            port = server.sockets[0].getsockname()[1]

            async def ask(text):
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(text)
                writer.write_eof()
                reply = await reader.read()
                writer.close()
                return reply
            big = b"x" * 1_000_000
            assert await asyncio.wait_for(asyncio.gather(ask(b"one"), ask(big)), 20) == [
                b"ONE", big.upper()]


async def test_forward_without_ollama_closes_and_goes_on(socket_path):
    async with await load("forward").serve("127.0.0.1", 0, socket_path) as server:
        port = server.sockets[0].getsockname()[1]
        for _ in range(2):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            assert await asyncio.wait_for(reader.read(), 5) == b""
            writer.close()


# ── APEX's key ────────────────────────────────────────────────────

@pytest.fixture
def litellm(monkeypatch):
    """A fake LiteLLM that answers each path with the status in .answers."""
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            server.calls.append((self.path, self.headers["Authorization"], body))
            self.send_response(server.answers[self.path])
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass
    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.calls, server.answers = [], {}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("LITELLM_MASTER_KEY", "sk-master")
    monkeypatch.setenv("LITELLM_APEX_KEY", "sk-apex")
    server.keys = load("keys")
    server.keys.URL = f"http://127.0.0.1:{server.server_port}"
    server.all_keys, server.keys.KEYS = server.keys.KEYS, server.keys.KEYS[:1]  # APEX's alone
    yield server
    server.shutdown()
    server.server_close()


def test_key_is_made_once_with_limits(litellm, capsys):
    litellm.answers = {"/key/update": 404, "/key/delete": 404, "/key/generate": 200}
    assert litellm.keys.main() == 0
    path, authorization, body = litellm.calls[-1]
    assert (path, authorization) == ("/key/generate", "Bearer sk-master")
    assert body == {"key": "sk-apex", "key_alias": "apex",
                    "models": ["local", "vision", "agent", "embed", "nemotron"],
                    "allowed_routes": ["/v1/chat/completions", "/v1/embeddings", "/v1/models"],
                    "max_budget": 5, "budget_duration": "30d"}

    litellm.calls.clear()
    litellm.answers = {"/key/update": 200}
    assert litellm.keys.main() == 0
    assert [call[0] for call in litellm.calls] == ["/key/update"]
    assert capsys.readouterr().out == "apex: ready\n" * 2


def test_hermes_gets_only_the_model_on_this_pc(litellm, monkeypatch, capsys):
    monkeypatch.setenv("LITELLM_HERMES_KEY", "sk-hermes")
    litellm.keys.KEYS = litellm.all_keys
    litellm.answers = {"/key/update": 200, "/key/delete": 404}
    assert litellm.keys.main() == 0
    assert litellm.calls[1][2] == {
        "key": "sk-hermes", "key_alias": "hermes", "models": ["agent"],
        "allowed_routes": ["/v1/chat/completions", "/v1/models"],
        "max_budget": 1, "budget_duration": "30d"}
    # A key it had before is taken away
    assert [c[::2] for c in litellm.calls[2:]] == [("/key/delete", {"key_aliases": ["claude"]})]
    assert capsys.readouterr().out == "apex: ready\nhermes: ready\nclaude: not set up\n"
    litellm.answers["/key/delete"] = 500
    assert litellm.keys.main() == 1
    assert "the old key could not be removed (500)" in capsys.readouterr().out


def test_the_paid_model_has_a_key_and_a_lasting_budget_of_its_own(litellm, monkeypatch, capsys):
    monkeypatch.setenv("LITELLM_HERMES_KEY", "sk-hermes")
    monkeypatch.setenv("LITELLM_CLAUDE_KEY", "sk-claude")
    litellm.keys.KEYS = litellm.all_keys
    litellm.answers = {"/key/update": 200}
    assert litellm.keys.main() == 0
    # No budget_duration: it never starts again from 0
    assert litellm.calls[2][2] == {
        "key": "sk-claude", "key_alias": "claude", "models": ["claude"],
        "allowed_routes": ["/v1/chat/completions"], "max_budget": 2}
    assert capsys.readouterr().out == "apex: ready\nhermes: ready\nclaude: ready\n"
    # No other key opens it
    assert [key["key_alias"] for key in litellm.all_keys if "claude" in key["models"]] == ["claude"]


@pytest.mark.parametrize("other", ["LITELLM_APEX_KEY", "LITELLM_MASTER_KEY"])
def test_a_key_used_twice_keeps_its_first_limits(litellm, monkeypatch, capsys, other):
    monkeypatch.setenv("LITELLM_HERMES_KEY", "sk-hermes")
    monkeypatch.setenv("LITELLM_CLAUDE_KEY", os.environ[other])
    litellm.keys.KEYS = litellm.all_keys
    litellm.answers = {"/key/update": 200}
    assert litellm.keys.main() == 1
    assert [call[2]["key_alias"] for call in litellm.calls] == ["apex", "hermes"]
    assert "claude: the same key as another one" in capsys.readouterr().out


def test_claude_is_optional_and_its_price_is_stated():
    environment = COMPOSE["services"]["litellm"]["environment"]
    for name in ("LITELLM_CLAUDE_KEY", "ANTHROPIC_API_KEY"):
        assert environment[name] == "${" + name + ":-}"  # LiteLLM starts without it
    (claude,) = [m for m in CONFIG["model_list"] if m["model_name"] == "claude"]
    # LiteLLM takes a model it doesn't know for free, and then no budget holds
    for where in ("litellm_params", "model_info"):
        price = prices.price_of(claude["litellm_params"]["model"])
        assert claude[where]["input_cost_per_token"] * 1_000_000 == pytest.approx(price.input)
        assert claude[where]["output_cost_per_token"] * 1_000_000 == pytest.approx(price.output)


def test_replaced_key_removes_the_old_one(litellm):
    litellm.answers = {"/key/update": 404, "/key/delete": 200, "/key/generate": 200}
    assert litellm.keys.main() == 0
    assert [call[0] for call in litellm.calls] == ["/key/update", "/key/delete", "/key/generate"]
    assert litellm.calls[1][2] == {"key_aliases": ["apex"]}


@pytest.mark.parametrize("answers, told, calls", [
    ({"/key/update": 500}, "failed (500)", 1),  # the key may well exist: change nothing
    ({"/key/update": 404, "/key/delete": 500}, "the old key could not be removed (500)", 2),
    ({"/key/update": 404, "/key/delete": 200, "/key/generate": 400}, "failed (400)", 3)])
def test_key_failure_is_told_without_the_key(litellm, capsys, answers, told, calls):
    litellm.answers = answers
    assert litellm.keys.main() == 1
    assert capsys.readouterr().out == f"apex: {told}\n"
    assert len(litellm.calls) == calls
