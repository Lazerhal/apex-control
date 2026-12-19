"""The Langfuse setup in infra/langfuse: what must stay true about it, what LiteLLM reports to it,
and its cleanup script."""
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import ModuleType, SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

INFRA = Path(__file__).resolve().parent.parent / "infra"
FOLDER = INFRA / "langfuse"
COMPOSE = yaml.safe_load((FOLDER / "docker-compose.yml").read_text())
SERVICES = COMPOSE["services"]
LITELLM = yaml.safe_load((INFRA / "litellm" / "docker-compose.yml").read_text())
LITELLM_CONFIG = yaml.safe_load((INFRA / "litellm" / "app" / "config.yaml").read_text())


# ── The setup ─────────────────────────────────────────────────────

def test_only_reachable_from_this_machine():
    ports = {name: service["ports"] for name, service in SERVICES.items() if "ports" in service}
    assert ports == {"page": ["127.0.0.1:3900:3000"]}
    for service in SERVICES.values():
        assert "network_mode" not in service and "privileged" not in service


def test_only_the_page_forwarder_could_reach_the_internet():
    networks = {name: set(service["networks"]) for name, service in SERVICES.items()}
    assert networks.pop("page") == {"edge", "page"}
    assert networks.pop("web") == {"data", "page", "litellm"}
    assert all(names == {"data"} for names in networks.values())
    assert COMPOSE["networks"]["data"] == COMPOSE["networks"]["page"] == {"internal": True}
    assert COMPOSE["networks"]["litellm"] == {"external": True, "name": "litellm_logs"}
    assert LITELLM["networks"]["logs"] == {"name": "litellm_logs", "internal": True}


def test_containers_are_pinned_and_limited():
    for name, service in SERVICES.items():
        assert re.fullmatch(r"[a-z./-]+@sha256:[0-9a-f]{64}", service["image"]), name
        assert service["cap_drop"] == ["ALL"], name
        assert service["security_opt"] == ["no-new-privileges:true"], name
        assert service["mem_limit"], name


def test_telemetry_and_sign_up_are_off():
    for name in ("web", "worker"):
        assert SERVICES[name]["environment"]["TELEMETRY_ENABLED"] == "false"
    assert SERVICES["web"]["environment"]["AUTH_DISABLE_SIGNUP"] == "true"


def test_no_secrets_in_the_files():
    for service in SERVICES.values():
        for name, value in service.get("environment", {}).items():
            if re.search(r"SECRET|PASSWORD|SALT|ENCRYPTION|PUBLIC_KEY|AUTH$|DATABASE_URL", name):
                assert re.search(r"\$\{\w+:\?", value), name


def test_litellm_reports_here_and_not_to_the_cloud():
    """LiteLLM's own langfuse_otel sends error texts, and to Langfuse's servers by default."""
    assert LITELLM_CONFIG["litellm_settings"]["callbacks"] == ["to_langfuse.logger"]
    assert LITELLM_CONFIG["litellm_settings"]["turn_off_message_logging"] is True
    router = LITELLM["services"]["litellm"]
    for name in ("LANGFUSE_OTEL_HOST", "LANGFUSE_HOST"):
        assert router["environment"][name] == "http://langfuse.internal:3000"
    for name in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        assert router["environment"][name].startswith("${" + name + ":?")
    assert "logs" in router["networks"]
    assert SERVICES["web"]["networks"]["litellm"] == {"aliases": ["langfuse.internal"]}


# ── What LiteLLM reports ──────────────────────────────────────────

@pytest.fixture
def to_langfuse(monkeypatch):
    """app/to_langfuse.py, with stand-ins for LiteLLM and OpenTelemetry: APEX doesn't have those."""
    class Logger:
        def __init__(self, **options):
            self.processor = self._get_span_processor()

    class Exporter:
        def __init__(self, **options):
            self.options, self.sent = options, []

        def export(self, spans):
            self.sent += spans
            return "sent"

    for name, parts in {
        "litellm.integrations.langfuse.langfuse_otel": {"LangfuseOtelLogger": Logger},
        "litellm.integrations.opentelemetry": {"OpenTelemetryConfig": SimpleNamespace},
        "opentelemetry.exporter.otlp.proto.http.trace_exporter": {"OTLPSpanExporter": Exporter},
        "opentelemetry.sdk.trace": {"ReadableSpan": SimpleNamespace},
        "opentelemetry.sdk.trace.export": {
            "BatchSpanProcessor": lambda exporter: exporter, "SpanExporter": object,
            "SpanExportResult": SimpleNamespace(SUCCESS="nothing to send")},
        "opentelemetry.trace": {"Status": lambda code: SimpleNamespace(status_code=code)},
    }.items():
        path = name.split(".")
        for end in range(1, len(path)):
            parent = ".".join(path[:end])
            if parent not in sys.modules:
                monkeypatch.setitem(sys.modules, parent, ModuleType(parent))
        module = ModuleType(name)
        vars(module).update(parts)
        monkeypatch.setitem(sys.modules, name, module)

    def load(**keys):
        for name in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
            monkeypatch.delenv(name, raising=False)
        for name, value in keys.items():
            monkeypatch.setenv(name, value)
        spec = importlib.util.spec_from_file_location(
            "to_langfuse", INFRA / "litellm" / "app" / "to_langfuse.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.logger.processor
    return load


SPAN = SimpleNamespace(
    name="scout.research", context="c", parent=None, resource="r", kind="k",
    instrumentation_scope="s", start_time=1, end_time=2, events=["the question"],
    status=SimpleNamespace(status_code="ERROR", description="the question"),
    attributes={"llm.model_name": "local", "llm.token_count.total": 30, "error.type": "Timeout",
                "llm.provider": "x" * 500, "langfuse.observation.input": "the question",
                "error.message": "could not read: the question", "metadata": "the question",
                "something.new": "the question"})


def test_only_known_fields_are_reported(to_langfuse):
    processor = to_langfuse(LANGFUSE_PUBLIC_KEY="pk", LANGFUSE_SECRET_KEY="sk")
    assert processor.export([SPAN]) == "sent"
    (sent,) = processor.exporter.sent
    assert "the question" not in str(sent)
    assert sent.attributes == {"llm.model_name": "local", "llm.token_count.total": 30,
                               "error.type": "Timeout", "llm.provider": "x" * 100}
    assert (sent.name, sent.status.status_code) == ("scout.research", "ERROR")


def test_reports_go_to_this_pc_whatever_the_settings_say(to_langfuse):
    processor = to_langfuse(LANGFUSE_PUBLIC_KEY="pk", LANGFUSE_SECRET_KEY="sk",
                            LANGFUSE_HOST="https://cloud.langfuse.com")
    assert processor.exporter.options["endpoint"] == (
        "http://langfuse.internal:3000/api/public/otel/v1/traces")


def test_without_keys_nothing_is_reported_and_litellm_still_starts(to_langfuse, capsys):
    processor = to_langfuse()
    assert processor.exporter is None and processor.export([SPAN]) == "nothing to send"
    assert "not reported" in capsys.readouterr().out


# ── The cleanup ───────────────────────────────────────────────────

@pytest.fixture
def langfuse():
    """A fake Langfuse with 1,200 old calls, on two pages."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            query = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            server.asked.append(query)
            first, last, more = (1000, 1200, {}) if "cursor" in query else (
                0, 1000, {"cursor": "next"})
            self.answer({"data": [{"traceId": f"t{n}"} for n in range(first, last)], "meta": more})

        def do_DELETE(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            server.deleted.append(body["traceIds"])
            self.answer({})

        def answer(self, body):
            self.send_response(server.status)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *args):
            pass
    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.asked, server.deleted, server.status = [], [], 200
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def cleanup(server, keep_days="90"):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    return subprocess.run(
        [node, str(FOLDER / "cleanup" / "cleanup.mjs"), "--once"], capture_output=True, text=True,
        timeout=60, env={"LANGFUSE_URL": f"http://127.0.0.1:{server.server_port}",
                         "LANGFUSE_PUBLIC_KEY": "pk-lf-x", "LANGFUSE_SECRET_KEY": "sk-lf-secret",
                         "KEEP_DAYS": keep_days})


def test_cleanup_deletes_every_old_call(langfuse):
    done = cleanup(langfuse)
    assert done.returncode == 0, done.stderr
    assert "delete 1200 calls" in done.stdout
    assert [len(ids) for ids in langfuse.deleted] == [500, 500, 200]
    assert len({i for ids in langfuse.deleted for i in ids}) == 1200
    for query in langfuse.asked:
        before = datetime.fromisoformat(query["toStartTime"])
        assert abs(datetime.now(timezone.utc) - timedelta(days=90) - before) < timedelta(minutes=2)


@pytest.mark.parametrize("keep_days", ["", "0", "ninety"])
def test_cleanup_without_a_sensible_limit_deletes_nothing(langfuse, keep_days):
    assert cleanup(langfuse, keep_days).returncode == 2
    assert langfuse.asked == langfuse.deleted == []


def test_cleanup_failure_is_told_without_the_key(langfuse):
    langfuse.status = 500
    done = cleanup(langfuse)
    assert done.returncode == 1 and langfuse.deleted == []
    assert "answered 500" in done.stderr and "sk-lf-secret" not in done.stdout + done.stderr
