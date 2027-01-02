"""Sentinel's service ingestors (src/service_ingest) and their part of the Integrations page
(GET /api/integrations, feeds). Railway, Render and Supabase are faked with httpx.MockTransport;
Search Console and GA4 with fake Google clients. Stripe and Gumroad come from Ledger's own tables."""
import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from src.service_ingest import ga4, railway, render, run, search_console, supabase
from src.service_ingest.base import IngestError, ServiceRead, text, worst
from src.service_ingest.targets import check_pairs, pairs

NOW = datetime(2026, 12, 24, 20, 0, tzinfo=timezone.utc)
P, E, S = ("3410c821-7bf5-4128-b33b-32b1018bdf6e", "de28258f-66cc-4d06-b694-cd685ed76220",
           "0e300cc7-7ae3-4f09-a99f-629e9b74327a")
RAILWAY_TOKEN = "11111111-2222-3333-4444-555555555555"
RENDER_KEY = "rnd_" + "a" * 32
RENDER_API, RENDER_WEB = "srv-d8kc913bc2fs73cdq75g", "srv-d8kca90js32c739pdjjg"
SUPABASE_TOKEN = "sbp_" + "b" * 40
REF = "gzdcrpcdoylwnvrctgqr"
SITE = "sc-domain:geargamedaily.com"
PROPERTY = "412345678"


# ── Settings ──────────────────────────────────────────────────────

def settings(**values):
    from src.config import Settings
    return Settings(**values)


def test_settings_take_each_source_by_project_key():
    s = settings(railway_services=f"GGD={P}/{E}/{S}", railway_tokens=f"GGD={RAILWAY_TOKEN}",
                 render_services=f"DCL={RENDER_API}, DCL={RENDER_WEB}", render_api_key=RENDER_KEY,
                 supabase_projects=f"DCL={REF}", supabase_access_token=SUPABASE_TOKEN,
                 search_console_sites=f"GGD={SITE},DCL=https://diycutlist.com/",
                 ga4_properties=f"GGD={PROPERTY}")
    found = [(t.project_key, t.source, t.target) for t in run.targets(s)]
    assert found == [("GGD", "railway", f"{P}/{E}/{S}"), ("DCL", "render", RENDER_API),
                     ("DCL", "render", RENDER_WEB), ("DCL", "supabase", REF),
                     ("GGD", "search_console", SITE),
                     ("DCL", "search_console", "https://diycutlist.com/"),
                     ("GGD", "ga4", PROPERTY)]
    assert run.configured_sources(s) == ["railway", "render", "supabase", "search_console", "ga4"]
    assert run.targets(settings()) == []


def test_services_without_their_key_read_nothing():
    s = settings(render_services=f"DCL={RENDER_API}", supabase_projects=f"DCL={REF}")
    assert run.targets(s) == []


@pytest.mark.parametrize("field, value, said", [
    ("render_services", "DCL", "KEY=value pairs"),
    ("render_services", "dcl=srv-d8kc913bc2fs73cdq75g", "KEY=value pairs"),
    ("render_services", "DCL=https://evil.example/", "DCL's value must be a Render service id"),
    ("render_services", f"DCL={RENDER_API},GGD={RENDER_API}", "same value as DCL"),
    ("render_services", f"DCL={RENDER_API},DCL={RENDER_API}", "twice"),
    ("railway_services", f"GGD={P}/{E}", "projectId/environmentId/serviceId"),
    ("railway_tokens", "GGD=not-a-token", "GGD's token must be a Railway project token"),
    ("railway_tokens", f"GGD={RAILWAY_TOKEN},GGD={RAILWAY_TOKEN}", "GGD twice"),
    ("supabase_projects", "DCL=Gzdcrpcdoylwnvrctgqr", "project ref"),
    ("search_console_sites", "GGD=geargamedaily.com", "sc-domain:"),
    ("search_console_sites", "GGD=javascript:alert(1)", "sc-domain:"),
    ("ga4_properties", "GGD=G-ABC123XYZ", "not the G-... measurement ID"),
    ("ga4_properties", "GGD=properties/412345678", "GA4 property ID"),
    ("ga4_properties", "GGD=412345678,DCL=412345678", "same value as GGD"),
])
def test_bad_pairs_are_refused(field, value, said):
    with pytest.raises(ValueError) as e:
        check_pairs(field, value)
    assert said in str(e.value)


def test_a_token_is_never_quoted_in_a_settings_error():
    secret = "sbp_" + "x" * 10  # too short: refused
    with pytest.raises(ValueError) as e:
        settings(supabase_access_token=secret)
    assert secret not in str(e.value)
    with pytest.raises(ValueError) as e:
        settings(railway_tokens="GGD=leaked-secret-value")
    assert "leaked-secret-value" not in str(e.value)
    with pytest.raises(ValueError) as e:
        settings(render_api_key="sk_live_whatever")
    assert "sk_live_whatever" not in str(e.value)


def test_one_railway_token_may_serve_two_keys_and_each_service_needs_one():
    check_pairs("railway_tokens", f"GGD={RAILWAY_TOKEN},APX={RAILWAY_TOKEN}")
    with pytest.raises(ValueError) as e:
        settings(railway_services=f"GGD={P}/{E}/{S}")
    assert "RAILWAY_TOKENS has no token for GGD" in str(e.value)


# A fake token in the shape Railway makes now: 50 characters, not a UUID
NEW_RAILWAY_TOKEN = "fake" + "Ab3_-" * 8 + "Zz9fak"


def test_railway_takes_old_uuid_tokens_and_current_longer_ones():
    assert len(NEW_RAILWAY_TOKEN) == 50
    for token in (RAILWAY_TOKEN, NEW_RAILWAY_TOKEN, RAILWAY_TOKEN.upper()):
        assert check_pairs("railway_tokens", f"GGD={token}") == f"GGD={token}"
    both = f"GGD={RAILWAY_TOKEN}, APX={NEW_RAILWAY_TOKEN}"
    assert check_pairs("railway_tokens", both) == both
    s = settings(railway_services=f"GGD={P}/{E}/{S}", railway_tokens=f"GGD={NEW_RAILWAY_TOKEN}")
    assert dict(pairs(s.railway_tokens)) == {"GGD": NEW_RAILWAY_TOKEN}
    assert [(t.project_key, t.source) for t in run.targets(s)] == [("GGD", "railway")]


@pytest.mark.parametrize("token", [
    "fake" + "x" * 23,  # 27 characters: too short to be a token
    "fake" + "x" * 197,  # 201: too long
    f'"{NEW_RAILWAY_TOKEN}"',
    f"'{NEW_RAILWAY_TOKEN}'",
    f"`{NEW_RAILWAY_TOKEN}`",
    NEW_RAILWAY_TOKEN[:20] + " " + NEW_RAILWAY_TOKEN[20:],
    NEW_RAILWAY_TOKEN[:20] + "\t" + NEW_RAILWAY_TOKEN[20:],
    NEW_RAILWAY_TOKEN[:20] + "\\" + NEW_RAILWAY_TOKEN[20:],
    NEW_RAILWAY_TOKEN[:20] + "\r\nX-Evil: 1" + NEW_RAILWAY_TOKEN[20:],
    NEW_RAILWAY_TOKEN[:20] + "é" + NEW_RAILWAY_TOKEN[20:],
    NEW_RAILWAY_TOKEN[:20] + "${UNSET_NAME}" + NEW_RAILWAY_TOKEN[20:],  # .env would expand it
    NEW_RAILWAY_TOKEN[:20] + "$" + NEW_RAILWAY_TOKEN[20:],
])
def test_railway_tokens_with_quotes_spaces_or_odd_lengths_are_refused_unquoted(token):
    with pytest.raises(ValueError) as e:
        check_pairs("railway_tokens", f"GGD={token}")
    said = str(e.value)
    assert "GGD's token must be a Railway project token" in said
    assert "no spaces, quotes" in said
    assert token not in said and NEW_RAILWAY_TOKEN[:20] not in said
    with pytest.raises(ValueError) as e:
        settings(railway_tokens=f"GGD={token}")
    assert NEW_RAILWAY_TOKEN[:20] not in str(e.value)


def test_railway_tokens_are_read_from_env_files_as_written(tmp_path, monkeypatch):
    """python-dotenv expands ${NAME}: a token holding it must be refused, not changed into
    another valid-looking one, while the other settings still expand."""
    from src.config import Settings
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    monkeypatch.delenv("UNSET_NAME", raising=False)
    env = tmp_path / ".env"
    changed = "A" * 32 + "${UNSET_NAME}" + "Z" * 8  # expanded, 40 letters: a valid shape
    env.write_text(f"MODEL_NAME=small\nVOICE_MODEL=${{MODEL_NAME}}\n"
                   f"RAILWAY_SERVICES=GGD={P}/{E}/{S}\nRAILWAY_TOKENS=GGD={changed}\n")
    with pytest.raises(ValueError) as e:
        Settings(_env_file=env)
    assert "GGD's token must be a Railway project token" in str(e.value)
    assert "A" * 32 not in str(e.value)

    env.write_text(f"MODEL_NAME=small\nVOICE_MODEL=${{MODEL_NAME}}\n"
                   f"RAILWAY_SERVICES=GGD={P}/{E}/{S}\nRAILWAY_TOKENS=GGD={NEW_RAILWAY_TOKEN}\n")
    s = Settings(_env_file=env)
    assert s.railway_tokens == f"GGD={NEW_RAILWAY_TOKEN}"
    assert s.voice_model == "small"  # other settings still expand ${NAME}


def test_url_prefix_sites_keep_their_path_case():
    check_pairs("search_console_sites", "GGD=https://example.com/Shop/,DCL=https://example.com/shop/")
    with pytest.raises(ValueError):  # the same property: only scheme and host ignore case
        check_pairs("search_console_sites", "GGD=https://Example.com/shop/,DCL=https://example.com/shop/")
    with pytest.raises(ValueError):
        check_pairs("search_console_sites", "GGD=sc-domain:example.com,DCL=sc-domain:EXAMPLE.com")


def test_pairs_split_at_the_first_equals():
    assert pairs(" A=b=c , ,D=e") == [("A", "b=c"), ("D", "e")]


def test_helpers():
    assert text("Fix\n\nbody") == "Fix" and text(None) is None and text("  ") is None
    assert text("a\x00b") == "a b" and len(text("x" * 500, 50)) == 50
    assert worst("good", "warn") == "warn" and worst("good", "bad", "warn") == "bad"
    assert worst("unknown", "good") == "good" and worst() == "unknown"


# ── Railway ───────────────────────────────────────────────────────

def deployment(status, sha="927ed6bd7891112cd676d4642995cfb9a2e2c786", message="Merge #20",
               at="2026-12-17T14:01:06.757Z", url=None):
    return {"id": "d", "status": status, "createdAt": at, "staticUrl": url,
            "meta": {"commitHash": sha, "commitMessage": message, "branch": "main"}}


@pytest.mark.parametrize("statuses, health", [
    (["SUCCESS", "REMOVED"], "good"),
    (["SLEEPING"], "good"),
    (["BUILDING", "SUCCESS"], "good"),  # a new deploy on its way, the old one serves
    (["FAILED", "SUCCESS"], "warn"),    # the new one failed, the old one still serves
    (["BUILDING"], "warn"),             # the very first deploy
    (["FAILED", "REMOVED"], "bad"),
    (["CRASHED", "REMOVED"], "bad"),
    (["REMOVED"], "bad"),
    # What crashed had taken the older one's place
    (["BUILDING", "CRASHED", "SUCCESS"], "warn"),
    (["FAILED", "CRASHED", "SUCCESS"], "bad"),
    (["SUCCESS", "CRASHED"], "good"),
])
def test_railway_health(statuses, health):
    found = railway.summarize([deployment(s) for s in statuses], "web", "https://railway.com/x")
    assert found.health == health and found.status == statuses[0]


def test_railway_facts_show_the_live_and_the_latest_deploy():
    found = railway.summarize([deployment("FAILED", sha="b" * 40, message="Break it\nbody"),
                               deployment("SUCCESS", url="web-production.up.railway.app")],
                              "web", "u")
    assert [(f.label, f.value) for f in found.facts] == [
        ("Live", "SUCCESS 927ed6b Merge #20"), ("Latest", "FAILED bbbbbbb Break it"),
        ("Site", "web-production.up.railway.app")]
    assert found.facts[0].at == "2026-12-17T14:01:06.757000+00:00"
    assert found.facts[2].url == "https://web-production.up.railway.app"
    for odd in ("evil.example", "https://web.up.railway.app", "web.up.railway.app/x",
                "up.railway.app.evil.example"):
        site = railway.summarize([deployment("SUCCESS", url=odd)], "web", "u").facts[-1]
        assert site.label == "Site" and site.url is None, odd
    assert railway.summarize([], None, "u").health == "unknown"


def mock(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_railway_read_sends_the_project_token_and_one_query():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"data": {
            "service": {"name": "web"},
            "deployments": {"edges": [{"node": deployment("SUCCESS")}]}}})
    async with mock(handler) as client:
        found = await railway.read(client, RAILWAY_TOKEN, P, E, S)
    (request,) = seen
    assert request.method == "POST" and str(request.url) == railway.URL
    assert request.headers["Project-Access-Token"] == RAILWAY_TOKEN
    assert "authorization" not in request.headers
    body = json.loads(request.content)
    assert body["variables"] == {"projectId": P, "environmentId": E, "serviceId": S}
    assert body["query"].lstrip().startswith("query ")  # a query, never a mutation
    assert found.name == "web" and found.health == "good"
    assert found.url == f"https://railway.com/project/{P}/service/{S}?environmentId={E}"


async def test_railway_errors_never_quote_railways_words():
    def refused(request):
        return httpx.Response(200, json={"errors": [{"message": f"Not Authorized {RAILWAY_TOKEN}"}],
                                         "data": None})
    async with mock(refused) as client:
        with pytest.raises(IngestError) as e:
            await railway.read(client, RAILWAY_TOKEN, P, E, S)
    assert "refused the query" in str(e.value) and RAILWAY_TOKEN not in str(e.value)

    def name_refused(request):  # the name failed, the deployments came: still a read
        return httpx.Response(200, json={"errors": [{"message": "no"}], "data": {
            "service": None, "deployments": {"edges": [{"node": deployment("SUCCESS")}]}}})
    async with mock(name_refused) as client:
        found = await railway.read(client, RAILWAY_TOKEN, P, E, S)
    assert found.name is None and found.health == "good"


@pytest.mark.parametrize("status, said", [
    (401, "Railway refused the key (401)"), (429, "slow down"), (502, "Railway answered 502")])
async def test_http_errors(status, said):
    async with mock(lambda r: httpx.Response(status, text=f"secret {RAILWAY_TOKEN}")) as client:
        with pytest.raises(IngestError) as e:
            await railway.read(client, RAILWAY_TOKEN, P, E, S)
    assert said in str(e.value) and RAILWAY_TOKEN not in str(e.value)


async def test_a_redirect_is_not_followed():
    from src.service_ingest.base import new_client
    async with new_client() as real:
        assert real.follow_redirects is False and real._trust_env is False
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(302, headers={"Location": "https://evil.example/"})
    async with mock(handler) as client:
        with pytest.raises(IngestError) as e:
            await render.read(client, RENDER_KEY, RENDER_API)
    assert calls == ["api.render.com"] and str(e.value) == "Render answered 302"


# ── Render ────────────────────────────────────────────────────────

RENDER_SERVICE = {"id": RENDER_API, "name": "project-planner-api", "suspended": "not_suspended",
                  "dashboardUrl": f"https://dashboard.render.com/web/{RENDER_API}",
                  "serviceDetails": {"url": "https://project-planner-api.onrender.com"}}


def deploy(status, sha="ec262451ff8e7701635e6821ee4fd616cabc9eac"):
    return {"deploy": {"id": "dep-1", "status": status, "createdAt": "2026-12-17T14:21:54Z",
                       "finishedAt": "2026-12-17T14:22:36Z",
                       "commit": {"id": sha, "message": "Merge #3\n\nbody"}}, "cursor": "c"}


@pytest.mark.parametrize("service, deploys, health, status", [
    ({}, ["live", "deactivated"], "good", "live"),
    ({}, ["build_in_progress", "live"], "good", "build_in_progress"),
    ({}, ["build_failed", "live"], "warn", "build_failed"),
    ({}, ["build_in_progress"], "warn", "build_in_progress"),
    ({}, ["build_failed", "deactivated"], "bad", "build_failed"),
    ({"suspended": "suspended"}, ["live"], "bad", "suspended"),
    ({}, [], "unknown", "no deploys"),
])
async def test_render_read(service, deploys, health, status):
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path.endswith("/deploys"):
            return httpx.Response(200, json=[deploy(s) for s in deploys])
        return httpx.Response(200, json={**RENDER_SERVICE, **service})
    async with mock(handler) as client:
        found = await render.read(client, RENDER_KEY, RENDER_API)
    assert (found.health, found.status) == (health, status)
    assert all(r.method == "GET" and r.headers["Authorization"] == f"Bearer {RENDER_KEY}"
               for r in seen)
    assert [r.url.path for r in seen] == [f"/v1/services/{RENDER_API}",
                                          f"/v1/services/{RENDER_API}/deploys"]
    assert found.name == "project-planner-api"
    assert found.url == f"https://dashboard.render.com/web/{RENDER_API}"
    if status == "live":
        assert [(f.label, f.value) for f in found.facts] == [
            ("Live", "live ec26245 Merge #3"),
            ("Site", "https://project-planner-api.onrender.com")]


def test_render_takes_only_its_own_dashboard_links():
    found = render.summarize({**RENDER_SERVICE, "dashboardUrl": "https://evil.example/",
                              "serviceDetails": {"url": "javascript:alert(1)"}},
                             [deploy("live")["deploy"]])
    assert found.url is None and [f.label for f in found.facts] == ["Live"]


# ── Supabase ──────────────────────────────────────────────────────

PROJECT = {"ref": REF, "name": "DIY Cutlist", "region": "us-east-1", "status": "ACTIVE_HEALTHY",
           "database": {"version": "17.12.0.002"}}


def supabase_handler(project=PROJECT, health=None, health_status=200, seen=None):
    health = health if health is not None else [
        {"name": n, "status": "ACTIVE_HEALTHY", "healthy": True} for n in supabase.SERVICES]

    def handler(request):
        if seen is not None:
            seen.append(request)
        if request.url.path.endswith("/health"):
            return httpx.Response(health_status, json=health)
        return httpx.Response(200, json=project)
    return handler


async def test_supabase_reads_status_and_service_health():
    seen = []
    async with mock(supabase_handler(seen=seen)) as client:
        found = await supabase.read(client, SUPABASE_TOKEN, REF)
    assert (found.health, found.status, found.name) == ("good", "ACTIVE_HEALTHY", "DIY Cutlist")
    assert [(f.label, f.value) for f in found.facts] == [
        ("Database", "Postgres 17.12.0.002 us-east-1"),
        ("Services", "db ok, auth ok, rest ok, storage ok")]
    assert found.url == f"https://supabase.com/dashboard/project/{REF}"
    assert all(r.method == "GET" for r in seen)
    # One comma-separated value, as Supabase's API reference gives it
    assert seen[1].url.params.get_list("services") == ["db,auth,rest,storage"]


async def test_supabase_unhealthy_service_is_bad():
    health = [{"name": "db", "status": "ACTIVE_HEALTHY"}, {"name": "auth", "status": "UNHEALTHY"}]
    async with mock(supabase_handler(health=health)) as client:
        found = await supabase.read(client, SUPABASE_TOKEN, REF)
    assert found.health == "bad" and found.facts[1].value == "db ok, auth unhealthy"


async def test_supabase_paused_project_is_bad_and_health_not_asked():
    seen = []
    async with mock(supabase_handler(project={**PROJECT, "status": "INACTIVE"}, seen=seen)) as client:
        found = await supabase.read(client, SUPABASE_TOKEN, REF)
    assert found.health == "bad" and "paused" in found.note and len(seen) == 1


@pytest.mark.parametrize("body", [b'{"db": "ok"}', b"null", b'"ok"'])
async def test_supabase_unreadable_health_fails_the_read(body):
    def handler(request):
        if request.url.path.endswith("/health"):
            return httpx.Response(200, content=body, headers={"Content-Type": "application/json"})
        return httpx.Response(200, json=PROJECT)
    async with mock(handler) as client:
        with pytest.raises(IngestError) as e:
            await supabase.read(client, SUPABASE_TOKEN, REF)
    assert str(e.value) == "Supabase's answer was not readable"


async def test_supabase_health_refused_keeps_the_status():
    async with mock(supabase_handler(health_status=403)) as client:
        found = await supabase.read(client, SUPABASE_TOKEN, REF)
    assert found.health == "good" and "Project admin: Read" in found.note


# ── Search Console ────────────────────────────────────────────────

class FakeRequest:
    def __init__(self, answer):
        self.answer = answer

    def execute(self):
        return self.answer


class FakeSearchConsole:
    def __init__(self, answers):
        self.answers, self.bodies = answers, []

    def searchanalytics(self):
        return self

    def query(self, siteUrl, body):
        self.bodies.append((siteUrl, body))
        return FakeRequest(self.answers[len(self.bodies) - 1])


class FakeCreds:
    def __init__(self, scopes):
        self.scopes, self.token, self.valid = scopes, "t", True


def test_search_console_windows_end_three_days_back():
    this, before = search_console.windows(date(2026, 12, 24))
    assert this == (date(2026, 12, 15), date(2026, 12, 21))
    assert before == (date(2026, 12, 8), date(2026, 12, 14))


def test_search_console_read(monkeypatch):
    from src.integrations import google
    fake = FakeSearchConsole([
        {"rows": [{"clicks": 120, "impressions": 4000, "ctr": 0.03, "position": 12.34}]},
        {"rows": [{"clicks": 100, "impressions": 5000, "ctr": 0.02, "position": 14.0}]},
        {"rows": [{"keys": ["best trail camera"], "clicks": 30},
                  {"keys": ["fishing\nreel"], "clicks": 10}]},
    ])
    monkeypatch.setattr(google, "_service", lambda *a, **k: fake)
    found = search_console.read_sync(SITE, date(2026, 12, 24),
                                     creds=FakeCreds(google.SCOPES + google.OPTIONAL_SCOPES))
    assert found.health == "good" and found.status == "Dec 15 to Dec 21"
    assert [(f.label, f.value) for f in found.facts] == [
        ("Clicks", "120 (+20% on the 7 days before)"),
        ("Impressions", "4,000 (-20% on the 7 days before)"),
        ("Click rate", "3.0%"), ("Average position", "12.3"),
        ("Top queries", "best trail camera, fishing")]
    assert [b[0] for b in fake.bodies] == [SITE] * 3
    assert fake.bodies[0][1] == {"startDate": "2026-12-15", "endDate": "2026-12-21", "rowLimit": 1}
    assert fake.bodies[2][1]["dimensions"] == ["query"]
    assert found.url == ("https://search.google.com/search-console?resource_id="
                         "sc-domain%3Ageargamedaily.com")


def test_search_console_without_data_or_scope(monkeypatch):
    from src.integrations import google
    fake = FakeSearchConsole([{}, {}])
    monkeypatch.setattr(google, "_service", lambda *a, **k: fake)
    found = search_console.read_sync(SITE, date(2026, 12, 24),
                                     creds=FakeCreds(google.SCOPES + google.OPTIONAL_SCOPES))
    assert found.health == "unknown" and "no data" in found.note and found.facts == []
    # What there was the week before is kept: -100% doesn't say how much that was
    before, window = {"clicks": 80, "impressions": 900}, (date(2026, 12, 15), date(2026, 12, 21))
    for this in (None, {"clicks": 0, "impressions": 3, "ctr": 0, "position": 40.0}):
        facts = search_console.summarize(SITE, this, before, [], window).facts
        assert ("Clicks the 7 days before", "80") in [(f.label, f.value) for f in facts]
    with pytest.raises(IngestError) as e:
        search_console.read_sync(SITE, date(2026, 12, 24), creds=FakeCreds(google.SCOPES))
    assert "rerun scripts/google_auth.py" in str(e.value)


def test_search_console_http_errors_are_its_own_words(monkeypatch):
    from googleapiclient.errors import HttpError
    from src.integrations import google

    class Refusing(FakeSearchConsole):
        def query(self, siteUrl, body):
            from httplib2 import Response
            resp = Response({"status": "403"})
            resp.reason = "Forbidden"

            class Req:
                def execute(self_inner):
                    raise HttpError(resp, b'{"error": "secret details"}')
            return Req()
    monkeypatch.setattr(google, "_service", lambda *a, **k: Refusing([]))
    with pytest.raises(IngestError) as e:
        search_console.read_sync(SITE, date(2026, 12, 24),
                                 creds=FakeCreds(google.SCOPES + google.OPTIONAL_SCOPES))
    assert "can't see this site" in str(e.value) and "secret" not in str(e.value)


def test_search_console_unreachable_is_its_own_words(monkeypatch):
    import httplib2
    from src.integrations import google

    class Unreachable(FakeSearchConsole):
        def query(self, siteUrl, body):
            class Req:
                def execute(self_inner):
                    raise httplib2.ServerNotFoundError("Unable to find the server at secret.host")
            return Req()
    monkeypatch.setattr(google, "_service", lambda *a, **k: Unreachable([]))
    with pytest.raises(IngestError) as e:
        search_console.read_sync(SITE, date(2026, 12, 24),
                                 creds=FakeCreds(google.SCOPES + google.OPTIONAL_SCOPES))
    assert str(e.value) == "Could not reach Search Console (ServerNotFoundError)"


def test_search_console_token_refresh_failing_is_its_own_words(monkeypatch):
    from google.auth.exceptions import TransportError
    from src.integrations import google

    class Offline(FakeSearchConsole):
        def query(self, siteUrl, body):
            class Req:
                def execute(self_inner):
                    raise TransportError("secret.host unreachable")
            return Req()
    monkeypatch.setattr(google, "_service", lambda *a, **k: Offline([]))
    with pytest.raises(IngestError) as e:
        search_console.read_sync(SITE, date(2026, 12, 24),
                                 creds=FakeCreds(google.SCOPES + google.OPTIONAL_SCOPES))
    assert str(e.value) == "Could not reach Search Console (TransportError)"


def test_search_console_refresh_failing_in_build_says_rerun(monkeypatch):
    from google.auth.exceptions import RefreshError
    from src.integrations import google

    def refusing(*a, **k):
        raise RefreshError("invalid_grant: secret words")
    monkeypatch.setattr(google, "_service", refusing)
    with pytest.raises(IngestError) as e:
        search_console.read_sync(SITE, date(2026, 12, 24),
                                 creds=FakeCreds(google.SCOPES + google.OPTIONAL_SCOPES))
    assert str(e.value) == google.EXPIRED
    assert "secret" not in str(e.value)


def test_search_console_broken_login_says_rerun(monkeypatch):
    from google.auth.exceptions import MalformedError
    from src.integrations import google

    def broken(*a, **k):
        raise MalformedError("secret words")
    monkeypatch.setattr(google, "_service", broken)
    with pytest.raises(IngestError) as e:
        search_console.read_sync(SITE, date(2026, 12, 24),
                                 creds=FakeCreds(google.SCOPES + google.OPTIONAL_SCOPES))
    assert str(e.value) == ("The Google login could not be used (MalformedError); "
                            "rerun scripts/google_auth.py")


def test_search_console_client_has_a_timeout(monkeypatch):
    from src.integrations import google
    seen = {}

    def fake_build(name, version, **kw):
        seen.update(kw)
        return FakeSearchConsole([{}, {}])
    monkeypatch.setattr(google, "build", fake_build)
    search_console.read_sync(SITE, date(2026, 12, 24),
                             creds=FakeCreds(google.SCOPES + google.OPTIONAL_SCOPES))
    assert seen["http"].http.timeout == search_console.TIMEOUT_SECONDS


def test_calendar_and_gmail_do_not_need_the_search_console_scope():
    from src.integrations import google
    assert google.SEARCH_CONSOLE_SCOPE not in google.SCOPES
    assert google.SEARCH_CONSOLE_SCOPE.endswith("webmasters.readonly")
    assert google.ANALYTICS_SCOPE not in google.SCOPES
    assert google.ANALYTICS_SCOPE.endswith("analytics.readonly")


# ── GA4 ───────────────────────────────────────────────────────────

class FakeGA4:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def properties(self):
        return self

    def runReport(self, property, body):
        self.calls.append((property, body))
        return FakeRequest(self.answers[len(self.calls) - 1])


def totals(users, sessions, views, rate):
    return {"metricHeaders": [{"name": m, "type": "TYPE_INTEGER"} for m in ga4.TOTALS],
            "rows": [{"metricValues": [{"value": str(v)} for v in (users, sessions, views, rate)]}]}


def no_rows():
    """A GA4 totals report for days with no data: its headers, no rows."""
    return {"metricHeaders": [{"name": m, "type": "TYPE_INTEGER"} for m in ga4.TOTALS],
            "kind": "analyticsData#runReport"}


PAGES = ("pagePath", "screenPageViews")
CHANNELS = ("sessionDefaultChannelGroup", "sessions")


def top(dimension, metric, *rows):
    return {"dimensionHeaders": [{"name": dimension}],
            "metricHeaders": [{"name": metric, "type": "TYPE_INTEGER"}],
            "rows": [{"dimensionValues": [{"value": name}], "metricValues": [{"value": str(n)}]}
                     for name, n in rows]}


def pages(*rows):
    return top(*PAGES, *rows)


def channels(*rows):
    return top(*CHANNELS, *rows)


def every_scope():
    from src.integrations import google
    return FakeCreds(google.SCOPES + google.OPTIONAL_SCOPES)


def test_ga4_read(monkeypatch):
    from src.integrations import google
    fake = FakeGA4([totals(240, 300, 900, 0.5432), totals(200, 300, 1000, 0.5),
                    pages(("/", 400), ("/reviews/trail-cameras\n", 120)),
                    channels(("Organic Search", 180), ("Direct", 90))])
    seen = {}

    def fake_service(name, version, login, timeout=None):
        seen.update(name=name, version=version, timeout=timeout)
        return fake
    monkeypatch.setattr(google, "_service", fake_service)
    found = ga4.read_sync(PROPERTY, creds=every_scope())
    assert (seen["name"], seen["version"], seen["timeout"]) == \
        ("analyticsdata", "v1beta", ga4.TIMEOUT_SECONDS)
    assert found.health == "good" and found.status == "last 7 days"
    assert [(f.label, f.value) for f in found.facts] == [
        ("Users", "240 (+20% on the 7 days before)"),
        ("Sessions", "300 (+0% on the 7 days before)"),
        ("Page views", "900 (-10% on the 7 days before)"),
        ("Engagement rate", "54.3%"),
        ("Top pages", "/ (400), /reviews/trail-cameras (120)"),
        ("Visits from", "Organic Search (180), Direct (90)")]
    assert [c[0] for c in fake.calls] == [f"properties/{PROPERTY}"] * 4
    assert fake.calls[0][1]["dateRanges"] == [{"startDate": "7daysAgo", "endDate": "yesterday"}]
    assert fake.calls[1][1]["dateRanges"] == [{"startDate": "14daysAgo", "endDate": "8daysAgo"}]
    assert fake.calls[2][1]["dimensions"] == [{"name": "pagePath"}]
    assert fake.calls[3][1]["dimensions"] == [{"name": "sessionDefaultChannelGroup"}]
    assert found.url == f"https://analytics.google.com/analytics/web/#/p{PROPERTY}/reports/intelligenthome"


def test_ga4_with_no_visits_needs_a_look_and_asks_nothing_more(monkeypatch):
    from src.integrations import google
    for answer in (no_rows(), {**no_rows(), "rows": []}, totals(0, 0, 0, 0)):
        fake = FakeGA4([answer, no_rows()])
        monkeypatch.setattr(google, "_service", lambda *a, **k: fake)
        found = ga4.read_sync(PROPERTY, creds=every_scope())
        assert found.health == "warn" and "no visits" in found.note and found.facts == []
        assert len(fake.calls) == 2
    monkeypatch.setattr(google, "_service", lambda *a, **k: FakeGA4([no_rows(), totals(1240, 1500, 3000, 0.5)]))
    found = ga4.read_sync(PROPERTY, creds=every_scope())
    assert [(f.label, f.value) for f in found.facts] == [("Users the 7 days before", "1,240")]
    near = ga4.summarize(PROPERTY, dict(zip(ga4.TOTALS, (1, 1, 1, 0.5))), dict(zip(ga4.TOTALS, (1000, 1, 1, 0.5))), [], [])
    assert ("Users the 7 days before", "1,000") in [(f.label, f.value) for f in near.facts]


def test_ga4_without_a_week_before_shows_no_change(monkeypatch):
    from src.integrations import google
    fake = FakeGA4([totals(10, 12, 30, 0.4), no_rows(), pages(), channels()])
    monkeypatch.setattr(google, "_service", lambda *a, **k: fake)
    found = ga4.read_sync(PROPERTY, creds=every_scope())
    assert [f.value for f in found.facts] == ["10", "12", "30", "40.0%"]


@pytest.mark.parametrize("answer", [no_rows(), {**no_rows(), "rows": [], "rowCount": 0}])
def test_ga4_totals_of_a_report_with_no_row_are_no_data(answer):
    assert ga4._totals(answer) is None


@pytest.mark.parametrize("answer", [
    # Grok's points on 2902533 and 040eef8: only a report of the metrics asked for is a week
    # with no data
    {}, {"rowCount": 0}, {"metricHeaders": "bad"}, {"metricHeaders": [], "rows": []},
    {"metricHeaders": [{"name": "activeUsers"}], "rows": [{"metricValues": [{"value": "1"}]}]},
    {"metricHeaders": [{"name": m} for m in ga4.TOTALS],
     "rows": [{"metricValues": [{"value": "x"}] * 4}]},
    {"metricHeaders": [{"name": m} for m in ga4.TOTALS], "rows": ["nope"]},
    {"metricHeaders": [{"name": m} for m in ga4.TOTALS], "rows": "nope"}, [], None,
    # CodeRabbit's points on 4f42930: a dimension, a second row, or rows promised and not sent
    {**totals(1, 2, 3, 0.5), "dimensionHeaders": [{"name": "country"}]},
    {**totals(0, 0, 0, 0), "rows": totals(0, 0, 0, 0)["rows"] * 2},
    {**no_rows(), "rowCount": 3},
])
def test_ga4_totals_in_another_shape_fail_the_read(answer):
    with pytest.raises(IngestError) as e:
        ga4._totals(answer)
    assert str(e.value) == "GA4's answer was not in the shape expected"


def test_ga4_top_reads_rows_and_an_empty_report():
    assert ga4._top(channels(("Direct", 5), ("", 2)), *CHANNELS) == [("Direct", 5)]
    assert ga4._top(channels(), *CHANNELS) == []
    assert ga4._top({**channels(), "rows": None, "rowCount": 0}, *CHANNELS) == []


@pytest.mark.parametrize("answer", [
    {}, {"rows": []}, top("sessionDefaultChannelGroup", "screenPageViews", ("/", 1)),
    {**channels(), "rows": "nope"}, {**channels(), "rows": ["nope"]},
    {**channels(), "rows": [{"dimensionValues": [{"value": "Direct"}],
                             "metricValues": [{"value": "x"}]}]},
    # Grok's point on 4a24a44: a missing or non-text name fails the read; only "" is skipped
    {**channels(), "rows": [{"dimensionValues": [{}], "metricValues": [{"value": "3"}]}]},
    {**channels(), "rows": [{"dimensionValues": [{"value": 7}],
                             "metricValues": [{"value": "3"}]}]},
    # CodeRabbit's points on 4f42930: the wrong dimension, rows promised and not sent, and a
    # name that is only control characters
    pages(("/news", 3)), {**channels(), "rowCount": 2}, channels(("\x00", 3)),
    [], None,
])
def test_ga4_top_in_another_shape_fails_the_read(answer):
    """Grok's point on 040eef8: a garbled top pages or channels report keeps the last good read."""
    with pytest.raises(IngestError):
        ga4._top(answer, *CHANNELS)


@pytest.mark.parametrize("answers", [
    [{"rows": [{"metricValues": "x"}], "metricHeaders": []}],
    [{}],
    [totals(10, 12, 30, 0.4), no_rows(), {"rows": "x"}],
])
def test_ga4_garbled_answer_is_not_taken_for_a_week_with_no_visits(monkeypatch, answers):
    """Grok's points on 2902533 and 040eef8: the read fails, so the job keeps the last good
    numbers."""
    from src.integrations import google
    fake = FakeGA4(answers)
    monkeypatch.setattr(google, "_service", lambda *a, **k: fake)
    with pytest.raises(IngestError):
        ga4.read_sync(PROPERTY, creds=every_scope())


def test_ga4_without_the_scope_says_rerun(monkeypatch):
    from src.integrations import google
    monkeypatch.setattr(google, "_service", lambda *a, **k: FakeGA4([]))
    with pytest.raises(IngestError) as e:
        ga4.read_sync(PROPERTY, creds=FakeCreds(google.SCOPES + (google.SEARCH_CONSOLE_SCOPE,)))
    assert str(e.value) == ("The Google login has no Analytics read: rerun scripts/google_auth.py "
                            "and allow it")


@pytest.mark.parametrize("status, said", [
    ("403", "can't see this property, or the Google Analytics Data API is off"),
    ("404", "GA4 has no such property"),
    ("400", "check the property ID in GA4_PROPERTIES"),
    ("429", "quota for this property is used up"),
    ("500", "GA4 answered 500"),
])
def test_ga4_http_errors_are_its_own_words(monkeypatch, status, said):
    from googleapiclient.errors import HttpError
    from httplib2 import Response
    from src.integrations import google

    class Refusing(FakeGA4):
        def runReport(self, property, body):
            resp = Response({"status": status})
            resp.reason = "Refused"

            class Req:
                def execute(self_inner):
                    raise HttpError(resp, b'{"error": "secret details"}')
            return Req()
    monkeypatch.setattr(google, "_service", lambda *a, **k: Refusing([]))
    with pytest.raises(IngestError) as e:
        ga4.read_sync(PROPERTY, creds=every_scope())
    assert said in str(e.value) and "secret" not in str(e.value)


def test_ga4_unreachable_or_expired_is_its_own_words(monkeypatch):
    import httplib2
    from google.auth.exceptions import RefreshError
    from src.integrations import google

    class Unreachable(FakeGA4):
        def runReport(self, property, body):
            class Req:
                def execute(self_inner):
                    raise httplib2.ServerNotFoundError("Unable to find the server at secret.host")
            return Req()
    monkeypatch.setattr(google, "_service", lambda *a, **k: Unreachable([]))
    with pytest.raises(IngestError) as e:
        ga4.read_sync(PROPERTY, creds=every_scope())
    assert str(e.value) == "Could not reach GA4 (ServerNotFoundError)"

    def refusing(*a, **k):
        raise RefreshError("invalid_grant: secret words")
    monkeypatch.setattr(google, "_service", refusing)
    with pytest.raises(IngestError) as e:
        ga4.read_sync(PROPERTY, creds=every_scope())
    assert str(e.value) == google.EXPIRED


# ── The job ───────────────────────────────────────────────────────

@pytest.fixture
def configure(monkeypatch):
    """Sets the service settings for one test (and empties Ledger's)."""
    from src.config import get_settings
    current = get_settings()
    names = ("railway_services", "railway_tokens", "render_services", "render_api_key",
             "supabase_projects", "supabase_access_token", "search_console_sites",
             "ga4_properties", "ledger_stripe_keys", "ledger_gumroad_token", "ledger_gumroad_products")

    def set_values(**values):
        for name in names:
            monkeypatch.setattr(current, name, values.get(name, ""))
        return current
    set_values()
    return set_values


async def new_project(client, name, key):
    res = await client.post("/api/projects", json={"name": name, "type": "saas", "key": key})
    assert res.status_code == 201, res.text
    return res.json()


def fake_services(render_status="live", supabase_status="ACTIVE_HEALTHY", fail=None):
    """One handler for Railway, Render and Supabase. fail: a host that answers 500."""
    calls = []

    def handler(request):
        host = request.url.host
        calls.append(host)
        if host == fail:
            return httpx.Response(500)
        if host == "backboard.railway.com":
            return httpx.Response(200, json={"data": {"service": {"name": "web"}, "deployments": {
                "edges": [{"node": deployment("SUCCESS")}]}}})
        if host == "api.render.com":
            if request.url.path.endswith("/deploys"):
                return httpx.Response(200, json=[deploy(render_status)])
            return httpx.Response(200, json=RENDER_SERVICE)
        if host == "api.supabase.com":
            return supabase_handler(project={**PROJECT, "status": supabase_status})(request)
        return httpx.Response(404)
    handler.calls = calls
    return handler


async def ingest(handler, now=NOW, settings=None):
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db, mock(handler) as client:
        return await run.ingest(db, now=now, settings=settings, client=client)


async def rows():
    from sqlalchemy import select
    from src.db.models import ServiceRead as Row
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        return {(r.source, r.target): r for r in (await db.execute(select(Row))).scalars()}


ALL = dict(railway_services=f"GGD={P}/{E}/{S}", railway_tokens=f"GGD={RAILWAY_TOKEN}",
           render_services=f"DCL={RENDER_API}", render_api_key=RENDER_KEY,
           supabase_projects=f"DCL={REF}", supabase_access_token=SUPABASE_TOKEN)


async def test_ingest_reads_and_stores_every_target(client, configure):
    await new_project(client, "GearGame Daily", "GGD")
    await new_project(client, "DIY Cut List", "DCL")
    configure(**ALL)
    handler = fake_services()
    # The page compares with the real clock: a fixed time would read as stale later
    now = datetime.now(timezone.utc).replace(microsecond=0)
    counts = await ingest(handler, now=now)
    assert counts == {"ok": 3, "failed": 0, "not_due": 0}
    stored = await rows()
    assert set(stored) == {("railway", f"{P}/{E}/{S}"), ("render", RENDER_API), ("supabase", REF)}
    r = stored[("render", RENDER_API)]
    assert (r.status, r.health, r.name, r.error) == ("live", "good", "project-planner-api", None)
    assert r.ok_at == now and r.checked_at == now
    assert r.facts[0] == {"label": "Live", "value": "live ec26245 Merge #3",
                          "at": "2026-12-17T14:22:36+00:00"}

    res = (await client.get("/api/integrations")).json()
    by_key = {p["project"]["key"]: p for p in res["projects"]}
    assert [f["source"] for f in by_key["DCL"]["feeds"]] == ["render", "supabase"]
    assert [f["source"] for f in by_key["GGD"]["feeds"]] == ["railway"]
    feed = by_key["GGD"]["feeds"][0]
    assert (feed["state"], feed["health"], feed["name"], feed["source_name"]) == \
        ("ok", "good", "web", "Railway")
    assert res["service_ingest"]["sources"] == ["railway", "render", "supabase"]
    assert res["service_ingest"]["enabled"] is True
    # No key reached the page
    text_ = json.dumps(res)
    for secret in (RAILWAY_TOKEN, RENDER_KEY, SUPABASE_TOKEN):
        assert secret not in text_


async def test_a_failed_read_keeps_the_last_good_data(client, configure):
    await new_project(client, "DIY Cut List", "DCL")
    configure(**ALL)
    await ingest(fake_services())
    later = NOW + timedelta(minutes=30)
    counts = await ingest(fake_services(fail="api.render.com"), now=later)
    assert counts["ok"] == 1 and counts["failed"] == 1
    r = (await rows())[("render", RENDER_API)]
    assert r.error == "Render answered 500" and r.status == "live" and r.ok_at == NOW
    assert r.checked_at == later
    feeds = (await client.get("/api/integrations")).json()["projects"][0]["feeds"]
    render_feed = feeds[0]
    assert render_feed["state"] == "error" and render_feed["error"] == "Render answered 500"
    assert render_feed["facts"]  # the last good read still shows


async def test_a_removed_project_keeps_what_was_read_and_is_no_mistake(client, configure):
    await new_project(client, "GearGame Daily", "GGD")
    dcl = await new_project(client, "DIY Cut List", "DCL")
    configure(**ALL)
    await ingest(fake_services())
    assert (await client.delete(f"/api/projects/{dcl['id']}")).status_code == 200
    handler = fake_services()
    assert await ingest(handler) == {"ok": 1, "failed": 0, "not_due": 0}  # no unknown_keys
    assert set(handler.calls) == {"backboard.railway.com"} and len(await rows()) == 3
    page = (await client.get("/api/integrations")).json()
    assert [p["project"]["key"] for p in page["projects"]] == ["GGD"]
    await client.post(f"/api/projects/{dcl['id']}/restore")
    page = (await client.get("/api/integrations")).json()
    assert {f["source"] for p in page["projects"] for f in p["feeds"]} == {"railway", "render", "supabase"}


async def test_one_that_comes_back_during_a_read_keeps_what_was_read(client, configure, monkeypatch):
    await new_project(client, "GearGame Daily", "GGD")
    dcl = await new_project(client, "DIY Cut List", "DCL")
    configure(**ALL)
    await ingest(fake_services())
    await client.delete(f"/api/projects/{dcl['id']}")
    forget = run._forget_unlisted

    async def meanwhile(*args):
        assert (await client.post(f"/api/projects/{dcl['id']}/restore")).status_code == 200
        await forget(*args)
    monkeypatch.setattr(run, "_forget_unlisted", meanwhile)
    await ingest(fake_services())
    assert len(await rows()) == 3


async def test_a_long_search_console_site_is_stored_cut_to_its_columns(client, configure,
                                                                        monkeypatch):
    await new_project(client, "GearGame Daily", "GGD")
    site = "https://geargamedaily.com/" + "a" * 180
    configure(search_console_sites=f"GGD={site}")

    async def fake_read(s, today):
        return ServiceRead(status="Dec 15 to Dec 21", health="good", name=s)
    monkeypatch.setattr(search_console, "read", fake_read)
    assert (await ingest(fake_services()))["ok"] == 1
    row = (await rows())[("search_console", site)]
    assert len(row.name) == 100 and row.name.endswith("…")


def test_a_target_longer_than_its_column_is_refused():
    with pytest.raises(ValueError):
        check_pairs("search_console_sites", "GGD=https://" + "a" * 253 + "/" + "b" * 60)


async def test_a_failed_save_does_not_stop_the_run(client, configure, monkeypatch):
    """A save the database refuses rolls the session back; the run still decides the next
    target (a Search Console row read before) without loading anything again."""
    from sqlalchemy.exc import SQLAlchemyError
    await new_project(client, "DIY Cut List", "DCL")
    configure(render_services=f"DCL={RENDER_API}", render_api_key=RENDER_KEY,
              search_console_sites=f"DCL={SITE}")

    async def fake_read(site, today):
        return ServiceRead(status="Dec 15 to Dec 21", health="good", name=site)
    monkeypatch.setattr(search_console, "read", fake_read)
    assert (await ingest(fake_services()))["ok"] == 2
    real_store = run.store

    async def refusing(db, project_id, target, now, read, error):
        if target.source == "render":
            await db.execute(__import__("sqlalchemy").text("select 1"))
            raise SQLAlchemyError("refused")
        return await real_store(db, project_id, target, now, read, error)
    monkeypatch.setattr(run, "store", refusing)
    counts = await ingest(fake_services(), now=NOW + timedelta(hours=1))
    assert counts == {"ok": 0, "failed": 1, "not_due": 1}


async def test_by_hand_with_nothing_set_up_drops_old_rows(client, configure, capsys):
    await new_project(client, "DIY Cut List", "DCL")
    configure(render_services=f"DCL={RENDER_API}", render_api_key=RENDER_KEY)
    await ingest(fake_services())
    configure()
    assert await run._main() == 0
    assert await rows() == {} and "nothing to read" in capsys.readouterr().out


async def test_bad_health_is_stored(client, configure):
    await new_project(client, "DIY Cut List", "DCL")
    configure(**ALL)
    await ingest(fake_services(render_status="build_failed", supabase_status="INACTIVE"))
    stored = await rows()
    assert stored[("render", RENDER_API)].health == "bad"
    assert stored[("supabase", REF)].health == "bad"


async def test_unknown_keys_and_removed_settings(client, configure):
    await new_project(client, "DIY Cut List", "DCL")
    configure(**ALL)  # GGD has no project
    counts = await ingest(fake_services())
    assert counts["unknown_keys"] == ["GGD"] and counts["ok"] == 2
    configure(render_services=f"DCL={RENDER_API}", render_api_key=RENDER_KEY)
    await ingest(fake_services())
    assert set(await rows()) == {("render", RENDER_API)}  # Supabase's row went with its setting


async def test_set_up_but_not_read_yet_shows_waiting(client, configure):
    await new_project(client, "DIY Cut List", "DCL")
    configure(render_services=f"DCL={RENDER_API}", render_api_key=RENDER_KEY)
    (feed,) = (await client.get("/api/integrations")).json()["projects"][0]["feeds"]
    assert (feed["source"], feed["state"], feed["target"]) == ("render", "waiting", RENDER_API)


async def test_stale_after_missed_runs(client, configure):
    await new_project(client, "DIY Cut List", "DCL")
    configure(render_services=f"DCL={RENDER_API}", render_api_key=RENDER_KEY)
    await ingest(fake_services(), now=datetime.now(timezone.utc) - timedelta(hours=3))
    (feed,) = (await client.get("/api/integrations")).json()["projects"][0]["feeds"]
    assert feed["state"] == "stale"


async def test_search_console_is_read_every_six_hours(client, configure, monkeypatch):
    await new_project(client, "GearGame Daily", "GGD")
    configure(search_console_sites=f"GGD={SITE}")
    reads = []

    async def fake_read(site, today):
        reads.append(today)
        return ServiceRead(status="Dec 15 to Dec 21", health="good", name=site)
    monkeypatch.setattr(search_console, "read", fake_read)
    assert (await ingest(fake_services()))["ok"] == 1
    assert (await ingest(fake_services(), now=NOW + timedelta(hours=1)))["not_due"] == 1
    assert (await ingest(fake_services(), now=NOW + timedelta(hours=6)))["ok"] == 1
    assert reads == [NOW.date(), (NOW + timedelta(hours=6)).date()]


async def test_ga4_is_stored_shown_and_read_every_six_hours(client, configure, monkeypatch):
    await new_project(client, "GearGame Daily", "GGD")
    configure(ga4_properties=f"GGD={PROPERTY}")
    reads = []

    async def fake_read(property_id):
        reads.append(property_id)
        return ServiceRead(status="last 7 days", health="good", url=ga4.property_url(property_id),
                           facts=[ga4.Fact(label="Users", value="240")])
    monkeypatch.setattr(ga4, "read", fake_read)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    assert (await ingest(fake_services(), now=now))["ok"] == 1
    assert (await ingest(fake_services(), now=now + timedelta(hours=1)))["not_due"] == 1
    assert reads == [PROPERTY]
    row = (await rows())[("ga4", PROPERTY)]
    assert (row.status, row.health, row.facts) == ("last 7 days", "good",
                                                   [{"label": "Users", "value": "240"}])
    res = (await client.get("/api/integrations")).json()
    (feed,) = res["projects"][0]["feeds"]
    assert (feed["source"], feed["source_name"], feed["state"], feed["target"]) == \
        ("ga4", "GA4", "ok", PROPERTY)
    assert feed["url"] == ga4.property_url(PROPERTY)
    assert res["service_ingest"]["sources"] == ["ga4"]
    assert (await ingest(fake_services(), now=now + timedelta(hours=6)))["ok"] == 1
    assert reads == [PROPERTY, PROPERTY]


async def test_an_unexpected_answer_fails_one_target(client, configure):
    await new_project(client, "DIY Cut List", "DCL")
    configure(**ALL)

    def handler(request):
        if request.url.host == "api.render.com":
            return httpx.Response(200, json=[1, 2] if "deploys" not in request.url.path else {})
        return fake_services()(request)
    counts = await ingest(handler)
    assert counts["failed"] == 1 and counts["ok"] == 1
    assert (await rows())[("render", RENDER_API)].error == "Render's answer was not readable"


async def test_run_job_raises_only_when_every_target_failed(client, configure, monkeypatch):
    await new_project(client, "DIY Cut List", "DCL")
    configure(render_services=f"DCL={RENDER_API}", render_api_key=RENDER_KEY)
    from src.service_ingest import base
    monkeypatch.setattr(base, "new_client", lambda: mock(lambda r: httpx.Response(500)))
    monkeypatch.setattr(run, "new_client", lambda: mock(lambda r: httpx.Response(500)))
    with pytest.raises(IngestError):
        await run.run_job()
    configure()
    await run.run_job()  # nothing set up: nothing read, and the old row goes
    assert await rows() == {}


async def test_run_job_off(configure, monkeypatch):
    configure(**ALL)
    from src.config import get_settings
    monkeypatch.setattr(get_settings(), "service_ingest", False)
    called = []
    monkeypatch.setattr(run, "ingest", lambda *a, **k: called.append(1))
    await run.run_job()
    assert called == []


async def test_any_error_fails_only_its_target(client, configure, monkeypatch):
    await new_project(client, "DIY Cut List", "DCL")
    configure(render_services=f"DCL={RENDER_API}", render_api_key=RENDER_KEY,
              search_console_sites=f"DCL={SITE}")

    async def broken(site, today):
        raise RuntimeError("secret words")
    monkeypatch.setattr(search_console, "read", broken)
    counts = await ingest(fake_services())
    assert counts["ok"] == 1 and counts["failed"] == 1
    row = (await rows())[("search_console", SITE)]
    assert row.error == "Search Console could not be read (RuntimeError)"


def test_the_job_is_scheduled():
    from src.scheduler.jobs import JOBS
    (job,) = [j for j in JOBS if j.id == "service-ingest"]
    assert job.module == "sentinel" and job.timeout_seconds > run.RUN_SECONDS


# ── Stripe and Gumroad, from Ledger ───────────────────────────────

async def test_stripe_and_gumroad_come_from_ledger(client, configure):
    from src.db.models import IncomeRecord, IncomeSource
    from src.db.session import AsyncSessionLocal
    dcl = await new_project(client, "DIY Cut List", "DCL")
    vlf = await new_project(client, "VoltForge", "VLF")
    await new_project(client, "Other", "OTH")
    configure(ledger_stripe_keys="DCL=rk_live_" + "a" * 20, ledger_gumroad_token="g" * 30,
              ledger_gumroad_products="prod1=VLF")
    now = datetime.now(timezone.utc)
    async with AsyncSessionLocal() as db:
        db.add_all([
            IncomeSource(source="stripe", account="DCL", last_run_at=now, last_ok_at=now,
                         last_read=3),
            IncomeSource(source="gumroad", account="gumroad", last_run_at=now,
                         last_ok_at=now - timedelta(hours=1), last_error="Gumroad refused the key (401)"),
            IncomeRecord(source="stripe", account="DCL", external_id="txn_1", kind="sale",
                         project_id=dcl["id"], occurred_at=now - timedelta(days=2), currency="usd",
                         amount_minor=1000, fee_minor=59, net_minor=941),
            IncomeRecord(source="stripe", account="DCL", external_id="txn_2", kind="sale",
                         project_id=dcl["id"], occurred_at=now - timedelta(days=40),
                         currency="usd", amount_minor=500, fee_minor=0, net_minor=500),
        ])
        await db.commit()
    res = (await client.get("/api/integrations")).json()
    by_key = {p["project"]["key"]: p for p in res["projects"]}
    (stripe_feed,) = by_key["DCL"]["feeds"]
    assert (stripe_feed["source"], stripe_feed["state"], stripe_feed["name"]) == \
        ("stripe", "ok", "Stripe (DCL)")
    assert stripe_feed["facts"] == [{"label": "Last 30 days", "value": "$9.41 net from 1 sale",
                                     "url": None, "at": None}]
    (gumroad_feed,) = by_key["VLF"]["feeds"]
    assert gumroad_feed["state"] == "error"
    assert gumroad_feed["error"] == "Gumroad refused the key (401)"
    assert gumroad_feed["facts"][0]["value"] == "$0.00 net from 0 sales"
    assert by_key["OTH"]["feeds"] == []
    assert "rk_live_" not in json.dumps(res)


async def test_a_partly_refunded_sale_is_said(client, configure):
    from src.db.models import IncomeRecord, IncomeSource
    from src.db.session import AsyncSessionLocal
    vlf = await new_project(client, "VoltForge", "VLF")
    configure(ledger_gumroad_token="g" * 30, ledger_gumroad_products="prod1=VLF")
    now = datetime.now(timezone.utc)
    async with AsyncSessionLocal() as db:
        db.add_all([
            IncomeSource(source="gumroad", account="gumroad", last_run_at=now, last_ok_at=now),
            IncomeRecord(source="gumroad", account="gumroad", external_id="s1", kind="sale",
                         project_id=vlf["id"], product="prod1", occurred_at=now - timedelta(days=1),
                         currency="usd", amount_minor=1000, fee_minor=0, net_minor=1000,
                         partly_refunded=True)])
        await db.commit()
    (feed,) = (await client.get("/api/integrations")).json()["projects"][0]["feeds"]
    assert feed["facts"][0]["value"] == ("$10.00 net from 1 sale (1 partly refunded by an amount "
                                         "Gumroad does not give, so the net may be lower)")
