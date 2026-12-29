"""Scout's Grok tier, with a fake Grok program and fake models: nothing here reaches xAI.

The privacy rule (the master plan: no private data to outside models) is tested at every layer:
the pipeline, the tier itself, the API, Telegram and plain language. Only a public question goes to
Grok, and nothing but the question."""
import asyncio
import json
import os
import re
import sys
import uuid
from types import SimpleNamespace

import httpx
import pytest

from src.grok_review import SAFE_AT, ReviewError
from src.scout import grok as scout_grok
from src.scout.grok import (
    DENIED_TOOLS, PROMPT, SEARCH_TOOLS, TASK_TYPE, GrokTier, GrokUnavailable, build_prompt,
    parse_answer,
)
from src.scout.pipeline import LOCAL_ONLY_KEYS, Scout, ScoutError, may_ask_grok
from tests.test_scout import (  # noqa: F401  (fixtures, found by name)
    SEARXNG, FakeModel, FakeWeb, api, fake_scout, message, no_real_scout, public_dns,
)

ANSWER = ("Posts on X say it ships in March [1]; the maker's page agrees [2].\n\n"
          "Sources:\n[1] A post - https://x.com/someone/status/1\n"
          "[2] The maker's page - https://example.com/news")


class FakeGrok:
    """The tier as the pipeline sees it. Records every question it is given."""

    def __init__(self, error: str | None = None):
        self.error, self.calls = error, []

    async def ask(self, question, *, sensitive, project_id=None):
        self.calls.append({"question": question, "sensitive": sensitive})
        if self.error:
            raise GrokUnavailable(self.error)
        answer, sources = parse_answer(ANSWER)
        return scout_grok.Answer(answer, sources, "grok-4-fast", ["x_search"])


def make(grok=None, **models):
    web = FakeWeb()
    fakes = {"local": FakeModel("local", "Local answer [1].", models.get("local_error")),
             "nvidia": FakeModel("nvidia", "NVIDIA answer [1].", models.get("nvidia_error"))}
    grok = grok or FakeGrok()
    return Scout(SEARXNG, fakes, transport=web.transport, resolver=public_dns, grok=grok), grok, fakes, web


async def public_dns(host):
    """Every source name is public here unless named: no test looks a name up for real."""
    return {"intranet.example.com": ["10.0.0.5"]}.get(host, ["93.184.216.34"])


@pytest.fixture(autouse=True)
def no_real_lookups(monkeypatch):
    from src.scout import web
    real = web.public_address

    async def public_address(host, resolver=None):
        return await real(host, resolver=public_dns)
    monkeypatch.setattr(scout_grok, "public_address", public_address)


# ── The pipeline: who may reach Grok ──────────────────────────────

async def test_a_live_question_goes_to_grok_alone():
    scout, grok, models, web = make()
    report = await scout.research("When does the 5090 Ti ship?", live=True)
    assert (report.provider_used, report.model, report.offline) == ("grok", "grok-4-fast", False)
    assert report.answer.startswith("Posts on X say") and "Sources:" not in report.answer
    assert report.sources == [{"title": "A post", "url": "https://x.com/someone/status/1"},
                              {"title": "The maker's page", "url": "https://example.com/news"}]
    # Only the question went: no search, no pages, no other model
    assert grok.calls == [{"question": "When does the 5090 Ti ship?", "sensitive": False}]
    assert web.requests == [] and models["nvidia"].calls == models["local"].calls == []


@pytest.mark.parametrize("project", [None, "APX", "VLF", "BAT"])
async def test_a_private_question_never_reaches_grok(project):
    scout, grok, models, web = make()
    report = await scout.research("My shop's quote for ACME?", project, sensitive=True, live=True)
    assert grok.calls == []
    assert (report.provider_used, report.offline) == ("local", True)
    assert web.requests == [] and models["nvidia"].calls == []


@pytest.mark.parametrize("project", sorted(LOCAL_ONLY_KEYS) + ["vlf"])
async def test_a_local_only_projects_question_never_reaches_grok(project):
    scout, grok, models, web = make()
    report = await scout.research("Q?", project, live=True)
    assert grok.calls == []
    # The usual research, summarized on this PC only, and it says why Grok was left out
    assert (report.provider_used, report.offline) == ("local", False)
    assert models["nvidia"].calls == []
    assert report.fallback_reason == f"grok: questions of {project.upper()} never go to Grok"


def test_the_gate():
    assert may_ask_grok(None, False) is None and may_ask_grok("APX", False) is None
    assert may_ask_grok("APX", True) == may_ask_grok(None, True) == (
        "a private question never goes to Grok")
    for key in LOCAL_ONLY_KEYS:
        assert may_ask_grok(key.lower(), False) is not None


async def test_without_live_grok_is_never_asked():
    scout, grok, models, web = make()
    report = await scout.research("Q?")
    assert grok.calls == [] and report.provider_used == "nvidia"


async def test_grok_unavailable_falls_back_to_the_usual_research():
    scout, grok, models, web = make(FakeGrok("Grok is not installed on this PC"))
    report = await scout.research("Q?", live=True)
    assert len(grok.calls) == 1
    assert report.provider_used == "nvidia" and web.fetched()
    assert report.fallback_reason == "grok: Grok is not installed on this PC"
    # NVIDIA's log says why the earlier tier gave no answer
    assert models["nvidia"].about[0]["fallback_reason"] == "grok: Grok is not installed on this PC"


async def test_the_usual_research_gets_its_whole_time_after_grok(monkeypatch):
    from src.scout import pipeline
    from src.llm import ProviderError
    clock = [1000.0]
    monkeypatch.setattr(pipeline.time, "monotonic", lambda: clock[0])

    class SlowGrok(FakeGrok):
        async def ask(self, question, **kwargs):
            clock[0] += 150  # Grok used its whole time, then failed
            return await super().ask(question, **kwargs)
    scout, grok, models, web = make(SlowGrok("Grok took longer than 150 seconds"),
                                    nvidia_error=ProviderError("429"))
    report = await scout.research("Q?", live=True)
    assert report.provider_used == "local"
    assert models["local"].about[0]["gpu_wait"] == pipeline.RESEARCH_SECONDS


async def test_every_tier_failing_names_grok_too():
    from src.llm import ProviderError
    scout, grok, models, web = make(FakeGrok("Grok failed"), nvidia_error=ProviderError("429"),
                                    local_error=ProviderError("busy"))
    with pytest.raises(ScoutError, match="grok: Grok failed; nvidia: 429; local: busy"):
        await scout.research("Q?", live=True)


# ── The tier: what goes to Grok, and the daily limit ───────────────

class FakeAsk:
    def __init__(self, answer=ANSWER, error=None):
        self.answer, self.error, self.calls = answer, error, []

    async def __call__(self, prompt, *, timeout, run, args, tools, used):
        self.calls.append({"prompt": prompt, "args": args, "tools": tools})
        run.duration_ms = 10
        if self.error:
            raise ReviewError(self.error)
        run.status, run.error, run.model = "ok", None, "grok-4-fast"
        used.append("x_search")
        return self.answer


async def no_count():
    return 0


@pytest.fixture
def no_log(monkeypatch):
    logged = []

    async def log(run, *args, **kwargs):
        logged.append(run)
        return True
    monkeypatch.setattr(scout_grok, "log_run", log)
    return logged


async def test_a_private_question_is_refused_by_the_tier_itself(no_log):
    ask = FakeAsk()
    with pytest.raises(ValueError, match="never goes to Grok"):
        await GrokTier(ask, no_count).ask("Q?", sensitive=True)
    assert ask.calls == [] and no_log == []


async def test_only_the_question_goes_redacted_and_without_at_signs(no_log):
    ask = FakeAsk()
    question = ("What is @elonmusk saying? See @/home/hunter/.env and "
                "ghp_abcdefghijklmnopqrstuvwxyz0123 xai-ABCDEFGHIJKLMNOPQRSTUVWX")
    found = await GrokTier(ask, no_count).ask(question, sensitive=False)
    prompt = ask.calls[0]["prompt"]
    assert "@" not in prompt and f"{SAFE_AT}elonmusk" in prompt
    assert "ghp_" not in prompt and "xai-" not in prompt and prompt.count("[redacted]") == 2
    # The prompt is the fixed text and the question, nothing else
    start = prompt.index("QUESTION=====\n") + len("QUESTION=====\n")
    end = prompt.index("\n=====", start)
    body = prompt[start:end]
    assert body.startswith(f"What is {SAFE_AT}elonmusk saying?")
    template = PROMPT.format(at=SAFE_AT, start="S", end="E", question="Q").replace("@", SAFE_AT)
    shape = re.sub(r"=====[0-9a-f]{16} QUESTION=====", "S", prompt.replace(body, "Q"))
    assert re.sub(r"=====[0-9a-f]{16} END=====", "E", shape) == template
    assert found.answer.startswith("Posts on X say") and len(found.sources) == 2
    assert found.tools_used == ["x_search"]
    assert [run.task_type for run in no_log] == [TASK_TYPE]
    assert no_log[0].data_sensitivity == "low"


async def test_grok_keeps_only_its_search_tools(no_log):
    ask = FakeAsk()
    await GrokTier(ask, no_count).ask("Q?", sensitive=False)
    call = ask.calls[0]
    assert call["tools"] == SEARCH_TOOLS
    assert not {"web_fetch", "read_file", "run_terminal_cmd", "write", "grep"} & SEARCH_TOOLS
    args = call["args"]
    denied = set(args[args.index("--disallowed-tools") + 1].split(","))
    assert {"web_fetch", "read_file", "run_terminal_cmd", "write", "search_replace", "grep",
            "list_dir", "use_tool", "search_tool", "Agent"} <= denied
    assert not denied & SEARCH_TOOLS
    assert args[args.index("--sandbox") + 1] == "read-only"
    assert {"--no-subagents", "--no-memory", "--no-plan"} <= set(args)
    assert not {"--always-approve", "--yolo", "--allow", "--dangerously-skip-permissions"} & set(args)


async def test_the_daily_limit(no_log, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "scout_grok_per_day", 3)
    ask = FakeAsk()

    async def three():
        return 3
    with pytest.raises(GrokUnavailable, match="today's 3 live questions to Grok are used up"):
        await GrokTier(ask, three).ask("Q?", sensitive=False)
    monkeypatch.setattr(get_settings(), "scout_grok_per_day", 0)
    with pytest.raises(GrokUnavailable, match="SCOUT_GROK_PER_DAY=0"):
        await GrokTier(ask, no_count).ask("Q?", sensitive=False)
    assert ask.calls == []


async def test_turned_off(no_log, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "scout_grok", False)
    ask = FakeAsk()
    with pytest.raises(GrokUnavailable, match="SCOUT_GROK=false"):
        await GrokTier(ask, no_count).ask("Q?", sensitive=False)
    assert ask.calls == []


async def test_an_unreadable_count_sends_nothing(no_log):
    ask = FakeAsk()

    async def broken():
        raise OSError("no database")
    with pytest.raises(GrokUnavailable, match="count could not be read"):
        await GrokTier(ask, broken).ask("Q?", sensitive=False)
    assert ask.calls == []


@pytest.mark.parametrize("error, reason", [
    ("grok is not installed (see Grok review in the README).", "Grok is not installed on this PC"),
    ("Grok did not start within 60 seconds. token=abc123secret", "Grok did not start in time"),
    ("Grok reported tools it may not have (read_file, web_fetch), so it was stopped.",
     "Grok started with a tool it may not have: read_file, web_fetch"),
    ("Grok used the tool web_fetch, which it may not use, so it was stopped.",
     "Grok called a tool it may not use: web_fetch"),
    ("something new from Grok: abc123secret", "Grok failed"),
    # What the program printed after our sentence never becomes part of the reason
    ("Grok did not report that it has no tools, so it was stopped. (abc123secret)",
     "Grok did not report its tools"),
])
async def test_failures_are_told_in_scouts_words(no_log, error, reason, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "scout_grok_timeout", 240)  # the reason names it
    with pytest.raises(GrokUnavailable) as e:
        await GrokTier(FakeAsk(error=error), no_count).ask("Q?", sensitive=False)
    assert str(e.value).startswith(reason)
    assert "abc123secret" not in str(e.value) and "stderr" not in str(e.value)
    assert len(no_log) == 1 and no_log[0].task_type == TASK_TYPE  # it reached Grok: it counts


async def test_any_other_failure_falls_back(no_log):
    async def broken(prompt, **kwargs):
        raise RuntimeError("a bug")
    with pytest.raises(GrokUnavailable, match="^Grok failed$"):
        await GrokTier(broken, no_count).ask("Q?", sensitive=False)


async def test_a_log_that_raises_still_counts(monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "scout_grok_per_day", 1)
    monkeypatch.setattr(scout_grok, "_unlogged", {})

    async def raises(run, *args, **kwargs):
        raise OSError("database gone")
    monkeypatch.setattr(scout_grok, "log_run", raises)
    ask = FakeAsk()
    assert (await GrokTier(ask, no_count).ask("Q?", sensitive=False)).answer
    with pytest.raises(GrokUnavailable, match="used up"):
        await GrokTier(ask, no_count).ask("Q?", sensitive=False)


async def test_an_unlogged_question_still_counts(monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "scout_grok_per_day", 1)
    monkeypatch.setattr(scout_grok, "_unlogged", {})

    async def fails(run, *args, **kwargs):
        return False
    monkeypatch.setattr(scout_grok, "log_run", fails)
    ask = FakeAsk()
    await GrokTier(ask, no_count).ask("Q?", sensitive=False)
    with pytest.raises(GrokUnavailable, match="used up"):
        await GrokTier(ask, no_count).ask("Q?", sensitive=False)
    assert len(ask.calls) == 1


async def test_runs_are_logged_and_counted(db):
    """With the real log and count: a live question is a scout.grok row in model_runs."""
    before = await scout_grok.asked_today()
    await GrokTier(FakeAsk()).ask("Q?", sensitive=False)
    assert await scout_grok.asked_today() == before + 1
    row = await db.fetchrow("select provider, routing_class, status, data_sensitivity from model_runs "
                            "where task_type = $1 order by created_at desc limit 1", TASK_TYPE)
    assert dict(row) == {"provider": "xai", "routing_class": "plan", "status": "ok",
                         "data_sensitivity": "low"}


# ── Grok's answer ─────────────────────────────────────────────────

def test_sources_are_read_from_the_list():
    answer, sources = parse_answer(
        "Text [1] [2].\n\n**Sources:**\n1. Title one: https://a.example.com/x\n"
        "[2] <https://b.example.com/y>\n[3] [A post](https://x.com/a/status/2)\n")
    assert answer == "Text [1] [2]."
    assert sources == [{"title": "Title one", "url": "https://a.example.com/x"},
                       {"title": "https://b.example.com/y", "url": "https://b.example.com/y"},
                       {"title": "A post", "url": "https://x.com/a/status/2"}]


@pytest.mark.parametrize("text", [
    "No list here [1].",
    "Text.\nSources:\n[1] Bad - javascript:alert(1)",
    "Text.\nSources:\n[1] Not a source line at all",
])
def test_an_answer_without_a_usable_list_keeps_its_text(text):
    answer, sources = parse_answer(text)
    assert answer == text.strip() and sources == []


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:3000/api", "http://localhost/x", "http://10.0.0.5/", "http://[::1]/",
    "http://192.168.1.10/", "http://apex-api/x", "http://dashboard.local/", "http://x.internal/",
    "https://user:pass@example.org/", "ftp://example.org/x",
    # Addresses as a browser reads them
    "http://127.1/", "http://127.0.0.1./", "http://0x7f.1/", "http://0177.0.0.1/",
    "http://2130706433/", "http://localhost./", "http://[::ffff:127.0.0.1]/",
])
def test_a_source_on_this_pc_or_its_network_is_never_shown(url):
    answer, sources = parse_answer(f"Text [1] [2].\nSources:\n[1] T - {url}\n"
                                   "[2] Public - https://example.com/p")
    if url.startswith("ftp:"):
        assert sources == []  # not the list's shape: the text stays whole
    else:
        # The local one keeps its number without a link; the public one is still [2]
        assert sources == [{"title": scout_grok.LOCAL_SOURCE, "url": ""},
                           {"title": "Public", "url": "https://example.com/p"}]


async def test_a_source_whose_name_points_at_the_network_loses_its_link(no_log):
    text = ("Text [1] [2], see https://intranet.example.com/x and https://example.com/b.\n"
            "Sources:\n[1] Inside - https://intranet.example.com/a\n"
            "[2] Outside - https://example.com/b")
    found = await GrokTier(FakeAsk(text), no_count).ask("Q?", sensitive=False)
    # [2] still points at the second source
    assert found.sources == [{"title": scout_grok.LOCAL_SOURCE, "url": ""},
                             {"title": "Outside", "url": "https://example.com/b"}]
    assert "intranet" not in found.answer and scout_grok.LOCAL_LINK in found.answer
    assert "https://example.com/b" in found.answer


async def test_a_local_sources_place_shows_without_a_link_in_telegram():
    from src.telegram_bot import bot
    text = bot.scout_reply({"answer": "A [1] [2]", "provider_used": "grok", "sources": [
        {"title": scout_grok.LOCAL_SOURCE, "url": ""}, {"title": "T", "url": "https://example.com/b"}]})
    assert f"[1] {scout_grok.LOCAL_SOURCE}" in text and "[2] T\nhttps://example.com/b" in text


def test_local_links_are_taken_out_of_the_answer_text():
    answer, sources = parse_answer(
        "See http://127.0.0.1:3000/admin and https://example.com/a, also http://0x7f.1/x.\n"
        "Sources:\n[1] T - https://example.com/a")
    assert "127.0.0.1" not in answer and "0x7f" not in answer
    assert answer.count(scout_grok.LOCAL_LINK) == 2 and "https://example.com/a" in answer
    assert sources == [{"title": "T", "url": "https://example.com/a"}]


def test_a_public_ipv6_link_stays_whole():
    answer, _ = parse_answer("See https://[2606:4700:4700::1111]/dns and http://[::1]:8000/x.")
    assert "https://[2606:4700:4700::1111]/dns" in answer
    assert "::1]" not in answer and scout_grok.LOCAL_LINK in answer


async def test_a_lookup_that_breaks_counts_as_local(no_log, monkeypatch):
    async def broken(host, resolver=None):
        raise RuntimeError("resolver broke")
    monkeypatch.setattr(scout_grok, "public_address", broken)
    found = await GrokTier(FakeAsk(), no_count).ask("Q?", sensitive=False)
    assert [s["url"] for s in found.sources] == ["", ""]


def test_at_signs_come_back_in_the_answer():
    answer, _ = parse_answer(scout_grok.clean(f"{SAFE_AT}someone posted it", 100))
    assert answer == "@someone posted it"


# ── With a fake Grok program: the tools it reports and calls ───────

INIT = {"type": "system", "subtype": "init", "tools": ["web_search", "x_search"], "mcp_servers": [],
        "model": "grok-4-fast"}
CALL = {"type": "assistant", "message": {"content": [
    {"type": "server_tool_use", "id": "t1", "name": "x_search", "input": {"query": "q"}}]}}
CALL_RESULT = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1"}]}}
RESULT = {"type": "result", "subtype": "success", "is_error": False, "result": ANSWER}

FAKE_GROK = """#!{python}
import json, os, pathlib, sys
here = pathlib.Path({folder!r})
args = sys.argv[1:]
prompt = pathlib.Path(args[args.index("--prompt-file") + 1]).read_text()
(here / "call.json").write_text(json.dumps({{"args": args, "prompt": prompt, "env": dict(os.environ),
                                             "cwd_files": os.listdir("."),
                                             "home_files": os.listdir(os.environ["HOME"])}}))
for event in json.loads((here / "events.json").read_text()):
    print(json.dumps(event), flush=True)
"""


@pytest.fixture
def program(tmp_path, monkeypatch, no_log):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name, text in (("grok", FAKE_GROK), ("bwrap", "#!/bin/sh\n")):
        (bin_ / name).write_text(text.format(python=sys.executable, folder=str(tmp_path)))
        (bin_ / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("JWT_SECRET", "do-not-pass")

    def events(*events):
        (tmp_path / "events.json").write_text(json.dumps(list(events)))

    def call():
        path = tmp_path / "call.json"
        return json.loads(path.read_text()) if path.exists() else None
    events(INIT, CALL, CALL_RESULT, RESULT)
    return SimpleNamespace(events=events, call=call)


async def test_with_the_program(program):
    found = await GrokTier(count=no_count).ask("Q about @x?", sensitive=False)
    assert found.model == "grok-4-fast" and found.tools_used == ["x_search"]
    assert len(found.sources) == 2
    call = program.call()
    assert "@" not in call["prompt"] and "Q about" in call["prompt"]
    assert call["cwd_files"] == call["home_files"] == []
    assert "do-not-pass" not in call["env"].values()
    assert "--tools" not in call["args"] and "--disable-web-search" not in call["args"]


@pytest.mark.parametrize("events, reason", [
    # A tool that would read this PC, at the start
    ([{**INIT, "tools": ["x_search", "read_file"]}, RESULT],
     "Grok started with a tool it may not have: read_file"),
    ([{**INIT, "tools": ["web_fetch"]}, RESULT], "Grok started with a tool it may not have: web_fetch"),
    ([{**INIT, "mcp_servers": [{"name": "sentry"}]}, RESULT], "Grok did not report its tools"),
    ([{**INIT, "tools": None}, RESULT], "Grok did not report its tools"),
    # A call of one it never reported
    ([INIT, {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t2",
                                                          "name": "web_fetch"}]}}, RESULT],
     "Grok called a tool it may not use: web_fetch"),
    # A call with no name: stopped, and the reason says what it looked like (never its values)
    ([INIT, {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t2",
                                                          "input": {"url": "http://127.0.0.1/"}}]}},
      RESULT], "Grok sent a tool event Scout does not know: type tool_use, keys id, input, type"),
    # A result with no allowed call before it
    ([INIT, {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "zz"}]}},
      RESULT], "Grok sent a tool event Scout does not know: type tool_result, keys tool_use_id, type"),
    # A nameless call that reuses an allowed call's id is still a call, not a result
    ([INIT, {"type": "assistant", "message": {"content": [
        {"type": "server_tool_use", "id": "s1", "name": "x_search"},
        {"type": "tool_use", "tool_use_id": "s1"}]}}, RESULT],
     "Grok sent a tool event Scout does not know: type tool_use"),
    # A result that names a tool Grok may not use, also when it reuses an allowed call's id
    ([INIT, {"type": "user", "message": {"content": [{"type": "web_fetch_tool_result",
                                                     "tool_use_id": "zz"}]}}, RESULT],
     "Grok sent a tool event Scout does not know"),
    ([INIT, {"type": "assistant", "message": {"content": [
        {"type": "server_tool_use", "id": "s1", "name": "x_search"},
        {"type": "web_fetch_tool_result", "tool_use_id": "s1"}]}}, RESULT],
     "Grok sent a tool event Scout does not know: type web_fetch_tool_result"),
    # An id only a typed result showed is not an allowed call: its plain result stops Grok
    ([INIT, {"type": "user", "message": {"content": [
        {"type": "x_search_tool_result", "tool_use_id": "s7", "content": []},
        {"type": "tool_result", "tool_use_id": "s7"}]}}, RESULT],
     "Grok sent a tool event Scout does not know: type tool_result"),
    ([INIT, {**RESULT, "subtype": "error_max_turns"}], "Grok stopped without an answer"),
])
async def test_a_grok_that_breaks_the_rules_gives_no_answer(program, events, reason):
    program.events(*events)
    with pytest.raises(GrokUnavailable) as e:
        await GrokTier(count=no_count).ask("Q?", sensitive=False)
    assert str(e.value).startswith(reason)


@pytest.mark.parametrize("events", [
    # A search on xAI's side: the call is a server_tool_use, its result names the tool in its type
    [INIT, {"type": "assistant", "message": {"content": [
        {"type": "server_tool_use", "id": "s1", "name": "x_search"},
        {"type": "x_search_tool_result", "tool_use_id": "s1", "content": []}]}}, RESULT],
    # Its result alone, with no call shown: the type names an allowed tool
    [INIT, {"type": "user", "message": {"content": [
        {"type": "web_search_tool_result", "tool_use_id": "s9", "content": []}]}}, RESULT],
    # A result that points at its call by tool_use_id on the call itself
    [INIT, {"type": "assistant", "message": {"content": [
        {"type": "server_tool_use", "tool_use_id": "s3", "name": "web_search"}]}},
     {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "s3"}]}}, RESULT],
    # A typed result with no id, then its call
    [INIT, {"type": "user", "message": {"content": [
        {"type": "web_search_tool_result", "content": []}]}},
     {"type": "assistant", "message": {"content": [
         {"type": "server_tool_use", "id": "s5", "name": "web_search"}]}}, RESULT],
    # A typed result first, then the call for the same search
    [INIT, {"type": "user", "message": {"content": [
        {"type": "x_search_tool_result", "tool_use_id": "s4", "content": []}]}},
     {"type": "assistant", "message": {"content": [
         {"type": "server_tool_use", "id": "s4", "name": "x_search"}]}}, RESULT],
    # The call, then its typed result with no id
    [INIT, {"type": "assistant", "message": {"content": [
        {"type": "server_tool_use", "id": "s6", "name": "web_search"},
        {"type": "web_search_tool_result", "content": []}]}}, RESULT],
    # The call, its result with its id, then an id-less result of the same search
    [INIT, {"type": "assistant", "message": {"content": [
        {"type": "server_tool_use", "id": "s8", "name": "web_search"},
        {"type": "web_search_tool_result", "tool_use_id": "s8", "content": []},
        {"type": "web_search_tool_result", "content": []}]}}, RESULT],
])
async def test_search_results_go_through(program, events):
    program.events(*events)
    found = await GrokTier(count=no_count).ask("Q?", sensitive=False)
    assert found.answer.startswith("Posts on X say")
    # Each tool is listed once, whether its call, its result or both were shown
    assert len(found.tools_used) == 1 and set(found.tools_used) <= SEARCH_TOOLS


async def test_every_cited_source_is_kept(no_log):
    lines = "\n".join(f"[{n}] T{n} - https://example.com/{n}" for n in range(1, 22))
    found = await GrokTier(FakeAsk(f"A [21].\nSources:\n{lines}"), no_count).ask("Q?", sensitive=False)
    assert len(found.sources) == 21 and found.sources[20]["url"] == "https://example.com/21"


async def test_the_timeout_is_a_setting(no_log, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "scout_grok_timeout", 420)
    monkeypatch.setattr(get_settings(), "scout_grok_try_timeout", 120)
    ask = FakeAsk()
    seen = {}

    async def timed(prompt, *, timeout, **kwargs):
        seen["timeout"] = timeout
        return await ask(prompt, timeout=timeout, **kwargs)
    await GrokTier(timed, no_count).ask("Q?", sensitive=False)
    assert seen["timeout"] == 120  # one try's time


def test_telegram_waits_for_the_whole_grok_time(monkeypatch):
    from src.config import get_settings
    from src.scout.pipeline import RESEARCH_SECONDS
    from src.telegram_bot import bot
    monkeypatch.setattr(get_settings(), "scout_grok_timeout", 600)
    assert bot.scout_live_timeout() > 600 + RESEARCH_SECONDS


async def test_the_reviews_still_allow_no_tool_at_all(program):
    """The PR reviewer's own path is unchanged: a search tool stops a review."""
    from src.grok_review import ask_grok
    with pytest.raises(ReviewError, match="did not report that it has no tools"):
        await ask_grok("hello")
    program.events({**INIT, "tools": []}, CALL, RESULT)
    with pytest.raises(ReviewError, match="used a tool although it reported none"):
        await ask_grok("hello")


# ── The API, Telegram and plain language ──────────────────────────

@pytest.fixture
def live_scout(app):
    from src.api.routers.scout import get_scout
    scout, grok, models, web = make()
    app.dependency_overrides[get_scout] = lambda: scout
    yield SimpleNamespace(scout=scout, grok=grok, models=models, web=web)
    app.dependency_overrides.pop(get_scout, None)


async def test_the_endpoint_stores_grok_reports(client, live_scout, db):
    res = await client.post("/api/scout/research", json={"question": "Q?", "live": True})
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["provider_used"], body["fallback_reason"]) == ("grok", None)
    row = await db.fetchrow("select provider_used, model, sensitive from scout_reports where id = $1",
                            uuid.UUID(body["id"]))
    assert dict(row) == {"provider_used": "grok", "model": "grok-4-fast", "sensitive": False}


async def test_the_endpoint_never_sends_a_private_question(client, live_scout, db):
    res = await client.post("/api/scout/research",
                            json={"question": "Q?", "live": True, "sensitive": True})
    assert res.status_code == 200, res.text
    assert live_scout.grok.calls == [] and live_scout.web.requests == []
    assert res.json()["offline"] is True
    payload = json.loads(await db.fetchval(
        "select payload from events where kind = 'scout.research.completed'"))
    assert payload["live"] is False  # private wins: it was never live


async def test_a_local_only_projects_event_is_not_live(client, live_scout, db):
    res = await client.post("/api/projects", json={"name": "VoltForge", "type": "saas", "key": "VLF"})
    assert res.status_code == 201
    await client.post("/api/scout/research", json={"question": "Q?", "live": True, "project": "VLF"})
    payload = json.loads(await db.fetchval(
        "select payload from events where kind = 'scout.research.completed'"))
    assert payload["live"] is False


async def test_the_endpoint_never_sends_a_local_only_projects_question(client, live_scout, db):
    res = await client.post("/api/projects", json={"name": "VoltForge", "type": "saas", "key": "VLF"})
    assert res.status_code == 201
    res = await client.post("/api/scout/research",
                            json={"question": "Q?", "live": True, "project": "VLF"})
    assert res.status_code == 200, res.text
    assert live_scout.grok.calls == [] and live_scout.models["nvidia"].calls == []
    body = res.json()
    assert body["provider_used"] == "local"
    assert body["fallback_reason"] == "grok: questions of VLF never go to Grok"


async def test_the_event_says_live_without_the_question(client, live_scout, db):
    """The event says the question was live, never the question itself."""
    res = await client.post("/api/scout/research", json={"question": "Unusual words?", "live": True})
    assert res.status_code == 200
    payload = json.loads(await db.fetchval(
        "select payload from events where kind = 'scout.research.completed'"))
    assert payload["live"] is True and payload["provider_used"] == "grok"
    assert "Unusual words" not in json.dumps(payload)


@pytest.mark.parametrize("text, live, sensitive, question", [
    ("/scout live What is X saying?", True, False, "What is X saying?"),
    ("/scout LIVE: What is X saying?", True, False, "What is X saying?"),
    ("/scout live\nWhat?", True, False, "What?"),
    # Private wins, in either order
    ("/scout live private My quote?", False, True, "My quote?"),
    ("/scout private live My quote?", False, True, "My quote?"),
    ("/scout What is live music?", False, False, "What is live music?"),
])
async def test_telegram(monkeypatch, text, live, sensitive, question):
    from src.telegram_bot import bot
    sent = []

    waits = []

    def handler(request):
        sent.append(json.loads(request.content))
        waits.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={"id": "x", "answer": "A", "sources": [],
                                         "provider_used": "grok" if live else "local",
                                         "offline": sensitive})
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(handler)))
    update, replies = message(text)
    await bot.cmd_scout(update, None)
    assert sent == [{"question": question, "sensitive": sensitive, **({"live": True} if live else {})}]
    # A live question waits for Grok's whole time and the research after it
    assert waits == [bot.scout_live_timeout() if live else bot.SCOUT_TIMEOUT_SECONDS]
    if live:
        assert replies[0].startswith("Asking Grok") and bot.SCOUT_GROK_MARK in replies[-1]


def test_telegram_says_why_grok_was_not_used():
    from src.telegram_bot import bot
    text = bot.scout_reply({"answer": "A", "provider_used": "nvidia", "sources": [],
                            "fallback_reason": "grok: Grok is not installed on this PC; nvidia: x"},
                           live=True)
    assert text.startswith("Grok was not used (Grok is not installed on this PC)")
    assert "Grok was not used" not in bot.scout_reply(
        {"answer": "A", "provider_used": "nvidia", "sources": []})


async def test_the_whole_way_from_telegram(api, live_scout, db):
    from src.telegram_bot import bot
    update, replies = message("/scout live private What did ACME quote?")
    await bot.cmd_scout(update, None)
    assert live_scout.grok.calls == []
    update, replies = message("/scout live What is X saying about Tormach?")
    await bot.cmd_scout(update, None)
    assert live_scout.grok.calls == [{"question": "What is X saying about Tormach?",
                                      "sensitive": False}]
    assert bot.SCOUT_GROK_MARK in replies[-1] and "https://x.com/someone/status/1" in replies[-1]


def test_denied_tools_and_search_tools_do_not_overlap():
    assert not set(DENIED_TOOLS) & SEARCH_TOOLS


def test_build_prompt_cuts_a_long_question():
    prompt = build_prompt("q" * 10_000)
    assert prompt.count("q") < 2_100


async def test_a_long_answer_keeps_all_thirty_sources(no_log):
    # The sources are at the end of Grok's text: the answer is cut, never the list
    body = "word " * (scout_grok.MAX_ANSWER // 2)
    lines = "\n".join(f"[{n}] {'A rather long source title ' * 20}{n} - "
                      f"https://news.example.com/{n}/{'a' * 1_500}" for n in range(1, 31))
    found = await GrokTier(FakeAsk(f"{body}[30].\n\nSources:\n{lines}\n"), no_count).ask(
        "Q?", sensitive=False)
    assert len(found.sources) == 30 and found.sources[29]["url"].startswith(
        "https://news.example.com/30/")
    assert len(found.answer) <= scout_grok.MAX_ANSWER + 1 and found.answer.endswith("…")
    assert "Sources:" not in found.answer


def test_the_grok_timeout_is_at_least_the_start_wait():
    from pydantic import ValidationError

    from src.config import Settings
    from src.grok_review import START_TIMEOUT
    with pytest.raises(ValidationError):
        Settings(database_url="postgresql://x", apex_session_secret="s", jwt_secret_key="j" * 40,
                 _env_file=None, scout_grok_timeout=START_TIMEOUT - 1)


async def test_each_tool_used_is_listed_once_in_order(program):
    program.events(INIT, {"type": "user", "message": {"content": [
        {"type": "web_search_tool_result", "content": []},
        {"type": "x_search_tool_result", "content": []},
        {"type": "web_search_tool_result", "content": []}]}},
        {"type": "assistant", "message": {"content": [
            {"type": "server_tool_use", "id": "s9", "name": "x_search"}]}}, RESULT)
    found = await GrokTier(count=no_count).ask("Q?", sensitive=False)
    assert found.tools_used == ["web_search", "x_search"]


async def test_slow_lookups_count_as_local(no_log, monkeypatch):
    async def slow(host, resolver=None):
        await asyncio.sleep(10)
    monkeypatch.setattr(scout_grok, "public_address", slow)
    monkeypatch.setattr(scout_grok, "LOOKUP_SECONDS", 0.05)
    found = await GrokTier(FakeAsk(), no_count).ask("Q?", sensitive=False)
    assert [s["url"] for s in found.sources] == ["", ""]


async def test_all_lookups_together_have_a_limit(no_log, monkeypatch):
    calls = []

    async def slowish(host, resolver=None):
        calls.append(host)
        await asyncio.sleep(0.03)
        return "93.184.216.34"
    monkeypatch.setattr(scout_grok, "public_address", slowish)
    monkeypatch.setattr(scout_grok, "LOOKUPS_SECONDS", 0.05)
    lines = "\n".join(f"[{n}] T{n} - https://h{n}.example.com/" for n in range(1, 11))
    found = await GrokTier(FakeAsk(f"A [10].\nSources:\n{lines}"), no_count).ask("Q?", sensitive=False)
    assert len(found.sources) == 10 and len(calls) < 10 and found.sources[-1]["url"] == ""


# ── Tries: a slow try is stopped and the question asked again ──────

class Clock:
    """time.monotonic for the tier, moved on by the fake Grok."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


class SlowThenFast(FakeAsk):
    """Runs out of each try's time slow times, then answers in 5 seconds."""

    def __init__(self, clock, slow, **kwargs):
        super().__init__(**kwargs)
        self.clock, self.slow, self.timeouts = clock, slow, []

    async def __call__(self, prompt, *, timeout, run, args, tools, used):
        self.timeouts.append(timeout)
        if len(self.timeouts) <= self.slow:
            self.clock.now += timeout
            run.duration_ms = int(timeout * 1000)
            raise ReviewError(f"Grok took longer than {timeout:g} seconds. stderr")
        self.clock.now += 5
        return await super().__call__(prompt, timeout=timeout, run=run, args=args, tools=tools,
                                      used=used)


@pytest.fixture
def clock(monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "scout_grok_timeout", 240)
    monkeypatch.setattr(get_settings(), "scout_grok_try_timeout", 90)
    found = Clock()
    monkeypatch.setattr(scout_grok, "time", found)
    return found


async def test_a_slow_try_is_asked_again(no_log, clock):
    ask = SlowThenFast(clock, slow=1)
    found = await GrokTier(ask, no_count).ask("Q?", sensitive=False)
    assert found.answer.startswith("Posts on X say") and ask.timeouts == [90, 90]
    assert len(no_log) == 2  # each try is a run, logged and counted


async def test_the_tries_stay_inside_the_whole_time(no_log, clock):
    ask = SlowThenFast(clock, slow=9)
    with pytest.raises(GrokUnavailable, match=r"^Grok took longer than 240 seconds \(3 tries\)$"):
        await GrokTier(ask, no_count).ask("Q?", sensitive=False)
    # 90 and 90, then the 60 left; then less than a start's wait is left
    assert ask.timeouts == [90, 90, 60] and sum(ask.timeouts) == 240


async def test_only_running_out_of_time_is_tried_again(no_log, clock):
    ask = FakeAsk(error="Grok used the tool web_fetch, which it may not use, so it was stopped.")
    with pytest.raises(GrokUnavailable, match="Grok called a tool it may not use"):
        await GrokTier(ask, no_count).ask("Q?", sensitive=False)
    assert len(ask.calls) == 1


async def test_another_try_needs_room_under_the_days_limit(no_log, clock, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "scout_grok_per_day", 1)
    ask = SlowThenFast(clock, slow=1)

    async def count():
        return len(no_log)  # the tries logged so far today
    with pytest.raises(GrokUnavailable, match="^Grok ran out of time on 1 try, and today's 1 live questions"):
        await GrokTier(ask, count).ask("Q?", sensitive=False)
    assert len(ask.timeouts) == 1


async def test_a_try_never_gets_more_than_the_whole_time(no_log, clock, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "scout_grok_try_timeout", 300)
    ask = SlowThenFast(clock, slow=0)
    await GrokTier(ask, no_count).ask("Q?", sensitive=False)
    assert ask.timeouts == [240]


def test_the_try_time_is_at_least_the_start_wait():
    from pydantic import ValidationError

    from src.config import Settings
    from src.grok_review import START_TIMEOUT
    with pytest.raises(ValidationError):
        Settings(database_url="postgresql://x", apex_session_secret="s", jwt_secret_key="j" * 40,
                 _env_file=None, scout_grok_try_timeout=START_TIMEOUT - 1)


# ── Citations: none points to nothing ─────────────────────────────

@pytest.mark.parametrize("text, kept", [
    ("A [1] [11].", "A [1]."),
    ("Python 3.14 [11][12], released [3].", "Python 3.14, released [3]."),
    ("A [2][12] b.", "A [2] b."),
    # Not citations: an index, a markdown link, a zero
    ("arr[11] and f(x)[12] stay", "arr[11] and f(x)[12] stay"),
    ("see [12](https://example.com)", "see [12](https://example.com)"),
    ("X [0] y", "X [0] y"),
])
def test_citations_past_the_sources_are_taken_out(text, kept):
    from src.scout.pipeline import without_dead_citations
    assert without_dead_citations(text, 10) == kept


def test_with_no_sources_the_answer_stays_whole():
    from src.scout.pipeline import without_dead_citations
    text = "Text [1].\nSources:\n[1] Not a source line"
    assert without_dead_citations(text, 0) == text


async def test_a_live_answer_cites_only_its_sources():
    class Citing(FakeGrok):
        async def ask(self, question, *, sensitive, project_id=None):
            found = await super().ask(question, sensitive=sensitive, project_id=project_id)
            found.answer += " Also [12]."
            return found
    scout, grok, models, web = make(Citing())
    report = await scout.research("Q?", live=True)
    assert report.provider_used == "grok" and "[12]" not in report.answer
    assert report.answer.endswith("Also.")


async def test_the_time_left_bounds_the_tries_not_a_count(no_log, clock, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "scout_grok_timeout", 600)
    monkeypatch.setattr(get_settings(), "scout_grok_try_timeout", 60)
    ask = SlowThenFast(clock, slow=7)
    await GrokTier(ask, no_count).ask("Q?", sensitive=False)
    assert ask.timeouts == [60] * 8


async def test_a_count_that_breaks_after_a_try_keeps_its_own_reason(no_log, clock):
    ask, counts = SlowThenFast(clock, slow=1), []

    async def count():
        counts.append(1)
        if len(counts) > 1:
            raise OSError("no database")
        return 0
    with pytest.raises(GrokUnavailable, match="^today's Grok count could not be read$"):
        await GrokTier(ask, count).ask("Q?", sensitive=False)


async def test_a_slow_count_comes_out_of_the_try(no_log, clock):
    ask = SlowThenFast(clock, slow=0)

    async def slow_count():
        clock.now += 170  # 70 left: the try gets those, not its full 90
        return 0
    await GrokTier(ask, slow_count).ask("Q?", sensitive=False)
    assert ask.timeouts == [70]


async def test_an_answer_of_dead_citations_only_falls_back():
    class Citing(FakeGrok):
        async def ask(self, question, *, sensitive, project_id=None):
            found = await super().ask(question, sensitive=sensitive, project_id=project_id)
            found.answer = "[12]"
            return found
    scout, grok, models, web = make(Citing())
    report = await scout.research("Q?", live=True)
    assert report.provider_used != "grok"
    assert report.fallback_reason.startswith("grok: Grok's answer cited only sources it did not list")


async def test_a_try_the_count_left_no_time_for_is_not_counted(no_log, clock):
    ask, counts = SlowThenFast(clock, slow=1), []

    async def count():
        counts.append(1)
        if len(counts) == 2:
            clock.now += 100  # 90 used, then 100 more: 50 left, too little for another try
        return 0
    with pytest.raises(GrokUnavailable, match=r"^Grok took longer than 190 seconds$"):
        await GrokTier(ask, count).ask("Q?", sensitive=False)
    assert ask.timeouts == [90]  # one try ran, and the message counts no other


async def test_a_count_that_hangs_is_cut_at_the_deadline(no_log, monkeypatch):
    ask = FakeAsk()

    async def hangs():
        await asyncio.sleep(10)
    # A deadline 0.05 s away, as if the question had used its time already
    monkeypatch.setattr(scout_grok, "timeout_seconds", lambda: 0.05)
    with pytest.raises(GrokUnavailable, match="^Grok took longer than 0 seconds$"):
        await GrokTier(ask, hangs).ask("Q?", sensitive=False)
    assert ask.calls == []


async def test_the_shortest_timeout_still_asks_grok(no_log, clock, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "scout_grok_timeout", 60)

    async def count():
        clock.now += 0.5  # a moment passes before the try starts
        return 0
    ask = SlowThenFast(clock, slow=0)
    await GrokTier(ask, count).ask("Q?", sensitive=False)
    assert ask.timeouts == [59.5]


async def test_a_first_try_with_much_less_than_a_start_is_refused(no_log, clock, monkeypatch):
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "scout_grok_timeout", 60)

    async def count():
        clock.now += 20  # 40 left: well short of a start's wait
        return 0
    ask = SlowThenFast(clock, slow=0)
    with pytest.raises(GrokUnavailable, match="^Grok took longer than 20 seconds$"):
        await GrokTier(ask, count).ask("Q?", sensitive=False)
    assert ask.timeouts == []


@pytest.mark.parametrize("text, kept", [
    ("A [11]is true.", "A is true."),
    ("[docs](https://example.com/items/[11]) and [11](https://example.com)",
     "[docs](https://example.com/items/[11]) and [11](https://example.com)"),
    ("[docs](https://example.com/a_(v1)/[11]) [11].", "[docs](https://example.com/a_(v1)/[11])."),
    ("[docs](https://example.com/a_(v(1))/[11]) [11].",
     "[docs](https://example.com/a_(v(1))/[11])."),
    # An unclosed link is no link: its dead number goes
    ("[docs](https://example.com/[11] and more", "[docs](https://example.com/ and more"),
    ("See [release][11].\n\n[11]: https://example.com/release",
     "See [release][11].\n\n[11]: https://example.com/release"),
])
def test_citation_removal_leaves_links_and_words_whole(text, kept):
    from src.scout.pipeline import without_dead_citations
    assert without_dead_citations(text, 2) == kept


def test_punctuation_left_by_dead_citations_is_no_answer():
    from src.scout.pipeline import usable, without_dead_citations
    before = "[11], [12]."
    assert not usable(before, without_dead_citations(before, 2))
    assert usable("...", "...")  # an answer the removal did not touch stays as it is
    assert usable("Yes [11].", without_dead_citations("Yes [11].", 2))


async def test_punctuation_only_falls_back_too():
    class Citing(FakeGrok):
        async def ask(self, question, *, sensitive, project_id=None):
            found = await super().ask(question, sensitive=sensitive, project_id=project_id)
            found.answer = "[12], [13]."
            return found
    scout, grok, models, web = make(Citing())
    report = await scout.research("Q?", live=True)
    assert report.provider_used != "grok"


async def test_the_wait_for_the_count_lock_ends_at_the_deadline(no_log, monkeypatch):
    ask = FakeAsk()
    monkeypatch.setattr(scout_grok, "timeout_seconds", lambda: 0.05)
    await scout_grok._counting.acquire()  # another question holds the lock
    try:
        with pytest.raises(GrokUnavailable, match="^Grok took longer than 0 seconds$"):
            await GrokTier(ask, no_count).ask("Q?", sensitive=False)
    finally:
        scout_grok._counting.release()
    assert ask.calls == [] and scout_grok._in_flight == 0


async def test_a_count_that_times_out_itself_keeps_its_reason(no_log):
    async def broken():
        raise TimeoutError("the database did not answer")
    with pytest.raises(GrokUnavailable, match="^today's Grok count could not be read$"):
        await GrokTier(FakeAsk(), broken).ask("Q?", sensitive=False)
