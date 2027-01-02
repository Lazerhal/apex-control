"""The made-up answers the dashboard's pages are pictured with (src/forge_worker/pages.py): kept in
src/dashboard/page-answers.json, and checked here against the API as it is now.

A page of a Forge PR is opened in a sandbox with no API and no database, so these stand in for both.
Nothing in them is real. When an answer's shape changes, or a page asks for something new, write them
again and commit the file:

    PAGE_ANSWERS=write python -m pytest tests/test_page_answers.py
"""
import base64
import json
import os
import re
import struct
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select

from src import images
from src.llm import ProviderError

DASHBOARD = Path(__file__).parent.parent / "src" / "dashboard"
KEPT = DASHBOARD / "page-answers.json"
WRITE = os.environ.get("PAGE_ANSWERS") == "write"
# What the pages read. {id} is the first project's, or the idea's (url())
READS = """/auth/me /api/dashboard/summary /api/projects /api/projects/{id} /api/projects/{id}/notes
/api/projects/{id}/tasks /api/projects/{id}/changes /api/projects/{id}/removal /api/projects/removed /api/tasks /api/ideas /api/ideas/{id}/score /api/ideas/{id}/spec
/api/ideas/{id}/spec/versions/{id} /api/ideas/{id}/repo /api/idea-gates /api/workflow /api/events
/api/approvals /api/approvals/levels /api/control /api/change-requests /api/costs
/api/costs/claude-code /api/costs/local-work /api/costs/watchdog /api/ledger /api/ledger/purchases
/api/decisions /api/findings
/api/findings/check /api/findings/daily /api/friction /api/images /api/integrations /api/kill-scores
/api/prompts /api/prototype-scores /api/reports
/api/reuse /api/scout/reports /api/scout/scans /api/nexus /api/gpu /api/machine/now /api/machine/agent
/api/machine/modes /api/ventures /api/ventures/shop /api/machine/rules /api/machine/alerts /api/machine/history /api/machine/power /api/machine/fans
/api/weekly/reviews""".split()
NEEDED = {"/api/machine/history": {"sensor": "gpu0.temp_c", "hours": 24}, "/api/reports": {"period": "week"}}


class NoModel:
    model = "none"

    async def complete(self, *args, **kwargs):
        raise ProviderError("no model is asked for made-up answers")


def url(path: str, ids: dict[str, str]) -> str:
    """The path with the made-up ids in it. A spec's version is the first."""
    return (path.replace("/ideas/{id}", f"/ideas/{ids['idea']}").replace("/versions/{id}", "/versions/1")
            .replace("{id}", ids["project"]))


async def made_up(client, db) -> dict[str, str]:
    """Two made-up projects with a little of everything, and an idea with a spec. Returns the ids of the
    first project and the idea."""
    async def post(path, **body):
        res = await client.post(path, json=body)
        assert res.status_code in (200, 201), (path, res.text)
        return res.json()
    first = await post("/api/projects", name="Example Shop", key="EXS", type="saas", stage="live",
                       short_description="Sells made-up things", goal="Ten orders a day",
                       live_url="https://shop.example.com", monthly_cost_usd=42.5,
                       monthly_revenue_usd=310)
    second = await post("/api/projects", name="Example Blog", key="EXB", type="content-engine",
                        stage="active-development", short_description="Writes about made-up things")
    for project, title, priority in ((first, "Fix the checkout button", "high"),
                                     (first, "Write the shipping page", "medium"),
                                     (second, "Pick the first ten topics", "low")):
        await post(f"/api/projects/{project['id']}/tasks", title=title, priority=priority)
    await post(f"/api/projects/{first['id']}/notes", content="The supplier answers on Mondays.")
    # Tried once, and taken out again
    tried = await post("/api/projects", name="Example Trial", key="EXT", type="saas", local_path="~/repos/example-trial")
    assert (await client.delete(f"/api/projects/{tried['id']}")).status_code == 200
    idea = await post("/api/ideas", title="A made-up idea", raw_description="Something small that sells.")
    await post("/api/change-requests", project="EXS", text="Make the checkout button larger")
    await post("/api/approvals", type="newsletter.send", title="Send the made-up newsletter",
               description="To the ten people on the made-up list.", requested_by="made-up",
               project="EXB")
    await post("/api/decisions", project_id=first["id"], decision_made="Ship on Mondays only",
               rationale="The supplier answers on Mondays.", revisit_trigger="The supplier changes.",
               made_by="Example Owner")
    await post("/api/friction", project="EXS", text="The made-up deploy is slow", kind="annoyance")
    await post("/api/ledger/vendors", name="Example Hosting", category="hosting", amount_usd=20,
               projects=[{"project": "EXS"}])
    await post("/api/ledger/purchases", project="EXS", shop="Example Hardware", amount_usd=22.19, tax_usd=1.69,
               bought_on=str((datetime.now(timezone.utc) - timedelta(days=2)).date()))
    await post("/api/reuse", name="Made-up login form", type="component",
               description="Email and password, with its errors.", used_by=["EXS"], tags=["login"])
    await post("/api/prompts", title="Name a made-up shop", kind="writing", project="EXS",
               prompt="Give me ten names for a shop that sells made-up things.",
               result="Example Goods, and nine more.", model="made-up-model", rating=4, tags=["names"])
    from src import idea_spec
    from src.db.models import Idea, Project
    from src.db.session import AsyncSessionLocal
    from src.findings_ingest.sources import Draft
    from src.findings_ingest.store import save
    async with AsyncSessionLocal() as session:
        row = (await session.execute(select(Idea))).scalar_one()
        for said in ("A first, made-up answer.", "A better made-up answer."):
            idea_spec.keep(row, "\n\n".join(f"## {name}\n{said}" for name in idea_spec.SECTIONS), idea_spec.MODEL)
        await session.commit()
        await save(session, [Draft(
            source="sentry", project_key="EXS", ref="sentry example/1", type="bug-fix", severity="high",
            title="A made-up error on the checkout page", rationale="It happened 12 times.",
            signals=["12 events in 24 hours"], suggested_action="Look at the made-up stack trace.")])
    from src import approvals
    from src.ventures import drafts
    async with AsyncSessionLocal() as session:
        for kind, subject, said in (
                ("post", None, "I made a small shop for made-up things. Have a look: https://shop.example.com"),
                ("email", "A made-up shop your readers may like", "Hi,\n\nI run Example Shop. Would you take a look?")):
            await drafts.file(session, drafts.Draft(
                role="cmo", kind=kind, where="A made-up place", subject=subject, text=said,
                why="It is live.", sources=[drafts.Source(label="Its own description", text="Sells made-up things")]),
                await session.get(Project, uuid.UUID(first["id"])))
        # One he approved that is in Listmonk as a draft
        issue = await drafts.file(session, drafts.Draft(
            role="cmo", kind="newsletter", where="Listmonk, for the list “Example Shop news”", subject="Two new made-up things",
            text="Two things are new.\n\n## [A made-up lamp](https://shop.example.com/lamp)\n\nIt lights a made-up room.",
            sources=[drafts.Source(label="Published Jan 1", text="A made-up lamp", url="https://shop.example.com/lamp")]),
            await session.get(Project, uuid.UUID(first["id"])))
        await approvals.approve(session, issue, "made-up", "dashboard")
        drafts.hand(issue, drafts.Handed(words="In Listmonk, as a draft campaign",
                                         url="https://lists.example.com/admin/campaigns/1"))
        await session.commit()
    from src.ventures import shop
    res = await client.put("/api/ventures/shop/facts", json={
        "machines": "", "more": "",
        "name": "Example Machine Works", "work": "Made-up brackets", "area": "Exampleville",
        "signature": "Example Owner"})
    assert res.status_code == 200, res.text
    asked = shop.Ask(kind="reply", theirs="Hi, could you make one made-up bracket?")
    async with AsyncSessionLocal() as session:
        await drafts.file(session, drafts.Draft(
            role="cro", kind="reply", where="To them. You send it yourself: APEX has no address of theirs",
            text="Hi,\n\nThanks for your message. The price is [fill in: the price].\n\nExample Owner",
            why="You asked for a reply to their message.",
            sources=[drafts.Source(label="What they wrote", text=asked.theirs)], details={"ask": asked.model_dump()}))
    from src.events import emit
    from src.scout import scans
    from src.scout.scan_rules import Claim, Place, Rival, RivalPage, Scan
    today = datetime.now(timezone.utc).date()

    def claim(quote, url="https://forum.example.com/rules"):
        return Claim(quote=quote, url=url, page="A made-up page", read_on=today, whole=True)
    made = dict(project="EXS", name="Example Shop", on=today, result="thin", notes=["Only 1 found with something on "
                "a page to go by."], about="Example Shop: Sells made-up things.", searches=["made-up shops"],
                pages_read=3, private=False, models=["made-up-model"])
    for scan in (
            Scan(kind="growth", places=[Place(
                name="Example Forum", kind="community", url="https://forum.example.com", named_by=2,
                what=claim("A forum for people who buy made-up things"), fit="Its members buy such things.",
                rules=claim("Share your shop in the Friday thread"), promotion="limited")], **made),
            Scan(kind="competitors", rivals=[Rival(
                name="Example Rival", url="https://rival.example.com", named_by=2, named=claim("Example Rival sells too"),
                price=claim("Plans from $9 a month", "https://rival.example.com/pricing"),
                offers=[claim("Free delivery on made-up things", "https://rival.example.com/pricing")],
                pages=[RivalPage(url="https://rival.example.com/pricing", prices=["$9 a month"], read_on=today)])], **made)):
        await emit(scans.KIND, scans.EVENT_SOURCE, module="scout", target=f"EXS {scan.kind}",
                   project_id=first["id"], payload=scan.model_dump(mode="json"))
    from src.daily_findings import run
    await run(NoModel(), None)  # Oracle's list of the day
    for minutes in range(0, 180, 10):
        for sensor, value in (("gpu0.temp_c", 52 + minutes % 40 / 10), ("cpu.util_pct", 21 + minutes % 30)):
            await db.execute("insert into machine_readings (taken_at, source, sensor, value) values "
                             "(now() - make_interval(mins => $1), 'linux', $2, $3)", minutes, sensor, value)
    # A change request at each of Forge's steps, for the Workflow page. The merged one runs on Railway
    for text, values in (("Show the delivery day", "status = 'building'"),
                         ("Keep the cart for a week", "status = 'review', pr_number = 13"),
                         ("Say when something is sold out", "status = 'merged', pr_number = 12, finished_at = now()")):
        asked = await post("/api/change-requests", project="EXS", text=text)
        await db.execute(f"update change_requests set {values} where key = $1", asked["key"])
    await db.execute("update change_requests set pr_url = 'https://github.com/example/shop/pull/' || pr_number "
                     "where pr_number is not null")
    await db.execute("insert into service_reads (id, project_id, source, target, name, health, status, checked_at, "
                     "ok_at, facts) values (gen_random_uuid(), $1, 'railway', 'example', 'shop', 'good', 'SUCCESS', "
                     "now(), now(), $2)", first["id"], json.dumps([{
                         "label": "Live", "value": "SUCCESS aaaaaaa Say when something is sold out (#12)",
                         "at": datetime.now(timezone.utc).isoformat()}]))
    await db.execute("insert into jobs_registry (id, apscheduler_id, name, last_run, last_result) values "
                     "(gen_random_uuid(), 'heartbeat', 'Scheduler heartbeat', now(), 'ok')")
    await fans(db)
    await db.execute("update projects set owner = 'Example Owner'")
    # The pages are pictured as if every time in the answers had passed
    await db.execute("update approval_requests set expires_at = null")
    # A new build, and what the hourly job would have seen of it
    day = datetime.now(timezone.utc).date()
    await db.execute("update projects set metadata = coalesce(metadata, '{}') || $2 where id = $1", second["id"],
                     json.dumps({"prototype": {"first": str(day - timedelta(days=40)), "commit": "a" * 40, "code": 24,
                                               "tests": 2, "looked": str(day), "waiting": str(day),
                                               "own": {"leverage": {"value": 8, "reason": "Two more blogs can use it"},
                                                       "quality": {"value": 4, "reason": "It loses drafts"}}}}))
    return {"project": first["id"], "idea": idea["id"]}


async def fans(db):
    """Two made-up fan profiles: one with a change to make, one whose change is made and measured."""
    now = datetime.now(timezone.utc)
    figures = {"idle_c": 41.0, "idle_minutes": 400, "load_c": 74.0, "load_minutes": 90, "hot_minutes": 0}
    kept = {"error": None, "since": (now - timedelta(days=3)).isoformat(), "missing": [], "minutes": 900}
    change = {"how": "move", "curve": "Example curve", "fans": ["Example fan"], "at": 80, "from": 60, "to": 80}
    advice = {"at": (now - timedelta(hours=5)).isoformat(), "changes": [change], "hot": ["cpu"],
              "why": ["A made-up reason."], "before": {"cpu": 84.0, "gpu": None}}
    await db.execute(
        "insert into events (id, kind, source, module, payload) values "
        "(gen_random_uuid(), 'machine.fans', 'sentinel', 'sentinel', $1::jsonb)", json.dumps({
            "at": now.isoformat(), "problem": None, "to_send": [], "noticed": [
                {"at": (now - timedelta(days=1)).isoformat(), "profile": "normal"}],
            "profiles": {
                "normal": kept | {"verdict": "good", "figures": {"cpu": figures, "gpu": figures}},
                "high_performance": kept | {"verdict": "change", "figures": {
                    "cpu": figures | {"load_c": 84.0, "hot_minutes": 40}, "gpu": figures}},
                "quiet_build": kept | {"verdict": "watching", "missing": ["gpu"], "figures": {
                    "cpu": figures, "gpu": figures | {"load_c": None, "load_minutes": 0}}},
                "covert_sleep": kept | {"verdict": "watching", "minutes": 0, "figures": {}}},
            "advice": [
                advice | {"id": str(uuid.uuid4()), "profile": "normal", "state": "made", "closed_at": now.isoformat(),
                          "after": "The CPU is at 74°C under load now, 84°C before"},
                advice | {"id": str(uuid.uuid4()), "profile": "high_performance", "state": "open"}]}))


def landscape(width: int, height: int) -> bytes:
    """A made-up picture: a sun over two hills, as a small PNG."""
    def at(x: int, y: int) -> bytes:
        across, down = x / width, y / height
        if down > 0.7 + 0.5 * (across - 0.3) ** 2:
            return b"\x3b\x7a\x57"
        if down > 0.5 + 0.9 * (across - 0.8) ** 2:
            return b"\x6a\xa8\x7c"
        if (x - width * 0.3) ** 2 + (y - height * 0.3) ** 2 < (min(width, height) * 0.12) ** 2:
            return b"\xff\xd1\x66"
        return b"\x9c\xd0\xee"
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\0" + b"".join(at(x, y) for x in range(width)) for y in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))


def made_up_images(store: images.Store, project_id: str) -> None:
    """Three that were made, each in another shape, and one that wasn't."""
    now = datetime.now(timezone.utc)
    for number, (shape, prompt, project, error) in enumerate((
            ("square", "A made-up lake at sunrise, soft light, no people", project_id, None),
            ("wide", "Two green hills under a clear sky, wide view for the top of a made-up page, with room on "
                     "the right for a headline, calm colours, early morning, a little fog in the valley", project_id, None),
            ("portrait", "A tall made-up poster of the hills", None, None),
            ("landscape", "A made-up market with a hundred stalls", project_id,
             "The graphics card ran out of memory"))):
        at = (now - timedelta(minutes=5 + 25 * number)).isoformat()
        picture = images.Picture(
            id=f"00000000-0000-4000-8000-00000000000{number}", prompt=prompt, shape=shape, created_at=at,
            seed=number, requested_by="made-up", project_id=project, tries=1)
        if error:
            picture.status, picture.error = images.FAILED, error
            store.save(picture)
            continue
        picture.status, picture.made_at, picture.seconds = images.MADE, at, 9.5
        small = landscape(picture.size[0] // 8, picture.size[1] // 8)
        store.keep(picture, small, small)


@pytest.fixture
async def answers(app, client, db, tmp_path):
    if not WRITE:
        return json.loads(KEPT.read_text())
    ids, found = await made_up(client, db), {}
    maker = images.Maker(images.Store(tmp_path / "images"))
    made_up_images(maker.store, ids["project"])
    app.dependency_overrides[images.get_maker] = lambda: maker
    for path in READS:
        res = await client.get(url(path, ids), params=NEEDED.get(path))
        assert res.status_code == 200, (path, res.text)
        found[path] = res.json()
    pictures = {}
    for image in found["/api/images"]["images"]:
        if image["status"] == images.MADE:
            path = f"/api/images/{image['id']}/file"
            pictures[path] = base64.b64encode((await client.get(path)).content).decode()
    del app.dependency_overrides[images.get_maker]
    # As on a PC where it runs: an error on the page would read as a broken page
    found["/api/machine/agent"].update(reachable=True, version="1.0.0", error=None, choices={
        "fan_config": ["normal", "quiet"], "rgb_profile": ["normal", "off"]})
    found["/api/images"]["on"] = True
    found["/api/costs/claude-code"]["logs_state"]["folders"] = ["/home/example/.claude/projects"]
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    kept = {"made_up_at": now, "answers": found, "pictures": pictures}
    KEPT.write_text(json.dumps(kept, indent=1, ensure_ascii=False) + "\n")
    return kept


def route(app, path: str):
    path = path.replace("{id}", "00000000-0000-4000-8000-000000000000")
    # FastAPI keeps an included router whole, with its routes inside
    routes = [r for outer in app.routes
              for r in getattr(getattr(outer, "original_router", None), "routes", [outer])]
    return next((r for r in routes if "GET" in getattr(r, "methods", ()) and r.path_regex.match(path)),
                None)


def shape(answer):
    """The names in it, whatever the values."""
    if isinstance(answer, dict):
        return {name: shape(value) for name, value in answer.items()}
    return [shape(answer[0])] if isinstance(answer, list) and answer else None


async def test_the_answers_are_what_the_api_would_give(app, answers, client, db):
    old, ids = [], None
    for path, answer in answers["answers"].items():
        found = route(app, path)
        assert found is not None, f"the API has no GET {path} any more"
        if getattr(found, "response_model", None) is None:  # nothing says what it holds: ask it
            if WRITE:
                continue  # just asked
            ids = ids or await made_up(client, db)
            res = await client.get(url(path, ids), params=NEEDED.get(path))
            if shape(res.json()) != shape(answer):
                old.append(f"{path}: has other names in it than the API gives")
            continue
        try:
            TypeAdapter(found.response_model).validate_python(answer)
        except ValidationError as e:
            old.append(f"{path}: {e.error_count()} problems, the first at {e.errors()[0]['loc']}")
    assert not old, "\n".join(old) + "\nWrite them again (see the top of this file)"


async def test_every_page_has_its_answers(answers):
    asked = set()
    for file in [*DASHBOARD.glob("app/**/*.tsx"), *DASHBOARD.glob("components/**/*.tsx"),
                 *DASHBOARD.glob("lib/**/*.ts")]:
        # A call that names no method only reads
        for path in re.findall(r"""(?:apiFetch|fetchPage)\((?:\s*\w+ \?)?\s*['"`](/[^'"`]*)['"`]"""
                               r"""\s*(?:\)|:|,(?!\s*\{[^}]*\bmethod\b))""",
                               file.read_text()):
            path = re.sub(r"\?.*|\$\{\w*(?:Query\(|query\}|q\}).*", "", path)
            asked.add(re.sub(r"\$\{[^}]*\}", "{id}", path))
    assert len(asked) > 25 and not asked - set(answers["answers"]), "Add them to READS above"


def test_there_is_a_picture_for_every_made_image():
    kept = json.loads(KEPT.read_text())
    shown = kept["answers"]["/api/images"]["images"]
    assert {i["status"] for i in shown} == {images.MADE, images.FAILED}
    assert set(kept["pictures"]) == {f"/api/images/{i['id']}/file" for i in shown if i["status"] == images.MADE}
    assert all(base64.b64decode(p, validate=True).startswith(b"\x89PNG") for p in kept["pictures"].values())


def test_they_hold_no_error():
    def errors(value):
        if isinstance(value, dict):
            return [item for name, item in value.items() if name in ("error", "last_error") and item] \
                + [e for item in value.values() for e in errors(item)]
        return [e for item in value for e in errors(item)] if isinstance(value, list) else []
    # But for the one image that is there to show how a failed one looks
    assert errors(json.loads(KEPT.read_text())) == ["The graphics card ran out of memory"]


def test_nothing_in_them_is_real():
    from src.db.models import Project
    text = KEPT.read_text()
    assert Project.__table__.c.owner.default.arg not in text
    assert not re.search(r"(?i)lazerhal|geargame|cutlist|praxis|sk-[a-z0-9]|@(?!example)", text)
