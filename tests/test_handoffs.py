from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from src.config import get_settings
from tests.test_projects import NOWHERE

BODY = {"what_was_done": "a", "what_remains": "b", "next_model_should": "c"}


async def test_create_and_list(client, project, db):
    url = f"/api/projects/{project['id']}/handoffs"
    res = await client.post(url, json=BODY)
    assert res.status_code == 201, res.text
    assert res.json()["what_is_blocked"] == "Nothing"
    listed = (await client.get(url)).json()
    assert [h["id"] for h in listed] == [res.json()["id"]]
    assert await db.fetchval("select sync_status from doc_sync_states") == "db_ahead"


# 14 hours ahead of UTC and 10 behind: at any moment, one of them is on another day than UTC
@pytest.mark.parametrize("name", ["Pacific/Kiritimati", "Pacific/Honolulu"])
async def test_the_session_date_is_the_day_in_apex_time(client, project, monkeypatch, name):
    monkeypatch.setattr(get_settings(), "apex_timezone", name)
    res = await client.post(f"/api/projects/{project['id']}/handoffs", json=BODY)
    assert res.status_code == 201, res.text
    assert res.json()["session_date"] == str(datetime.now(ZoneInfo(name)).date())


async def test_list_returns_the_latest_ten(client, project):
    url = f"/api/projects/{project['id']}/handoffs"
    for n in range(12):
        await client.post(url, json={**BODY, "what_was_done": str(n)})
    listed = (await client.get(url)).json()
    assert [h["what_was_done"] for h in listed] == [str(n) for n in range(11, 1, -1)]


async def test_validation_and_not_found(client, project):
    assert (await client.post(f"/api/projects/{project['id']}/handoffs", json={})).status_code == 422
    assert (await client.post(f"/api/projects/{NOWHERE}/handoffs", json=BODY)).status_code == 404
    assert (await client.get(f"/api/projects/{NOWHERE}/handoffs")).status_code == 404


async def test_a_new_projects_list_is_empty(client, project):
    assert (await client.get(f"/api/projects/{project['id']}/handoffs")).json() == []
