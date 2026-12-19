"""The Hermes setup in infra/hermes: what must stay true about its sandbox."""
import asyncio
import importlib.util
import re
from pathlib import Path

import yaml

INFRA = Path(__file__).resolve().parent.parent / "infra"
FOLDER = INFRA / "hermes"
COMPOSE = yaml.safe_load((FOLDER / "docker-compose.yml").read_text())
CONFIG = yaml.safe_load((FOLDER / "app" / "config.yaml").read_text())
LITELLM = yaml.safe_load((INFRA / "litellm" / "docker-compose.yml").read_text())
MODELS = {model["model_name"]: model["litellm_params"] for model in yaml.safe_load(
    (INFRA / "litellm" / "app" / "config.yaml").read_text())["model_list"]}


def test_only_reachable_from_this_machine():
    ports = {name: service.get("ports", []) for name, service in COMPOSE["services"].items()}
    assert ports == {"hermes": [], "page": ["127.0.0.1:8642:8642"]}


def test_hermes_can_only_reach_the_router():
    assert COMPOSE["services"]["hermes"]["networks"] == ["page", "litellm"]
    # No way out, and none to the Docker host either
    closed = {"internal": True,
              "driver_opts": {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"}}
    assert COMPOSE["networks"]["page"] == closed
    name = COMPOSE["networks"]["litellm"]["name"]
    assert LITELLM["networks"]["hermes"] == {"name": name, **closed}
    # Nothing but LiteLLM itself is on that network
    assert [service for service, spec in LITELLM["services"].items()
            if "hermes" in spec["networks"]] == ["litellm"]


def test_containers_are_locked_down():
    for service in COMPOSE["services"].values():
        assert re.fullmatch(r"nousresearch/hermes-agent@sha256:[0-9a-f]{64}", service["image"])
        assert service["user"] == "10000:10000"
        assert service["read_only"] is True
        assert service["cap_drop"] == ["ALL"]
        assert service["security_opt"] == ["no-new-privileges:true"]
        assert not {"network_mode", "privileged", "cap_add", "pid", "extra_hosts"} & service.keys()
    # Its own data, and its settings to read. No folder of this PC
    assert COMPOSE["services"]["hermes"]["volumes"] == ["data:/opt/data", "./app:/apex:ro"]
    assert COMPOSE["services"]["page"]["volumes"] == ["./page:/apex:ro"]


def test_only_harmless_tools_are_on():
    assert CONFIG["platform_toolsets"] == {"api_server": ["memory", "todo"], "cli": [], "cron": []}
    assert {"terminal", "file", "code_execution", "browser", "web", "messaging", "delegation",
            "cronjob", "skills"} <= set(CONFIG["agent"]["disabled_toolsets"])
    assert CONFIG["telemetry"]["shared_metrics"] == {"enabled": False, "send": False}


def test_its_model_is_on_this_pc_with_enough_context():
    assert CONFIG["model"]["base_url"] == "http://litellm:4000/v1"
    model = MODELS[CONFIG["model"]["default"]]
    assert model["api_base"] == "http://ollama.internal:11434"
    assert model["num_ctx"] == CONFIG["model"]["context_length"] >= 64_000  # it refuses less
    # Ollama answers with one model at a time: APEX's question has to outlast Hermes's
    assert model["timeout"] + 60 <= MODELS["local"]["timeout"]


def test_no_secrets_in_the_files():
    environment = COMPOSE["services"]["hermes"]["environment"]
    assert environment["API_SERVER_KEY"].startswith("${HERMES_API_KEY:?")
    assert environment["LITELLM_HERMES_KEY"].startswith("${LITELLM_HERMES_KEY:?")
    assert CONFIG["model"]["api_key"] == "${LITELLM_HERMES_KEY}"
    assert "environment" not in COMPOSE["services"]["page"]


async def test_page_passes_on_both_ways(monkeypatch):
    spec = importlib.util.spec_from_file_location("hermes_forward", FOLDER / "page" / "forward.py")
    forward = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(forward)

    async def answer(reader, writer):
        writer.write((await reader.read()).upper())  # reads until the caller has finished
        await writer.drain()
        writer.close()

    async def ask(port, text):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(text)
        writer.write_eof()
        reply = await reader.read()
        writer.close()
        return reply

    connect = asyncio.open_connection
    async with await asyncio.start_server(answer, "127.0.0.1", 0) as hermes:
        target = hermes.sockets[0].getsockname()[1]

        async def open_connection(host, port):
            return await connect("127.0.0.1", target if host == "hermes" else port)
        monkeypatch.setattr(asyncio, "open_connection", open_connection)
        async with await asyncio.start_server(forward.visit, "127.0.0.1", 0) as page:
            port = page.sockets[0].getsockname()[1]
            big = b"x" * 1_000_000
            assert await asyncio.wait_for(asyncio.gather(ask(port, b"one"), ask(port, big)), 20) == [
                b"ONE", big.upper()]
            target = 1  # Hermes is down: the visitor is let go
            assert await asyncio.wait_for(ask(port, b""), 5) == b""
