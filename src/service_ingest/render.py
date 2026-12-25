"""Render: a service (suspended or not, its address) and its recent deploys.

Only GET /v1/services/{id} and GET /v1/services/{id}/deploys, with the API key as a bearer token.
Render's keys reach the whole account and have no read-only kind, so this module sends GETs only.
"""
import httpx

from src.service_ingest.base import Fact, IngestError, ServiceRead, iso, request_json, short_sha, text

BASE = "https://api.render.com/v1/services"
NAME = "Render"
DEPLOYS = 10

UNDERWAY = {"created", "queued", "build_in_progress", "update_in_progress",
            "pre_deploy_in_progress"}
FAILED = {"build_failed", "update_failed", "pre_deploy_failed"}


def _deploy_fact(label: str, deploy: dict) -> Fact:
    commit = deploy.get("commit") if isinstance(deploy.get("commit"), dict) else {}
    value = " ".join(part for part in (text(deploy.get("status"), 30) or "?",
                                       short_sha(commit.get("id")),
                                       text(commit.get("message"), 120)) if part)
    return Fact(label=label, value=value,
                at=iso(deploy.get("finishedAt")) or iso(deploy.get("createdAt")))


def summarize(service: dict, deploys: list[dict]) -> ServiceRead:
    name = text(service.get("name"), 100)
    dashboard = service.get("dashboardUrl")
    url = dashboard if isinstance(dashboard, str) and dashboard.startswith(
        "https://dashboard.render.com/") else None
    details = service.get("serviceDetails") if isinstance(service.get("serviceDetails"), dict) else {}
    site = details.get("url")
    facts = []
    if service.get("suspended") == "suspended":
        return ServiceRead(status="suspended", health="bad", name=name, url=url,
                           facts=facts, note="Render has suspended this service.")
    if not deploys:
        return ServiceRead(status="no deploys", health="unknown", name=name, url=url,
                           note="Render lists no deploys for this service.")
    latest = deploys[0]
    status = text(latest.get("status"), 30) or "unknown"
    live = next((d for d in deploys if d.get("status") == "live"), None)
    if live is not None:
        facts.append(_deploy_fact("Live", live))
    if latest is not live:
        facts.append(_deploy_fact("Latest", latest))
    if live is None:
        health = "warn" if status in UNDERWAY else "bad"
    elif status in FAILED:
        health = "warn"  # the newest failed; an older one still serves
    else:
        health = "good"
    if isinstance(site, str) and site.startswith("https://"):
        facts.append(Fact(label="Site", value=text(site, 200) or site, url=site))
    return ServiceRead(status=status, health=health, name=name, url=url, facts=facts)


async def read(client: httpx.AsyncClient, key: str, service_id: str) -> ServiceRead:
    headers = {"Authorization": f"Bearer {key}"}
    service = await request_json(client, NAME, "GET", f"{BASE}/{service_id}", headers)
    deploys = await request_json(client, NAME, "GET", f"{BASE}/{service_id}/deploys", headers,
                                 params={"limit": DEPLOYS})
    if not isinstance(service, dict) or not isinstance(deploys, list):
        raise IngestError(f"{NAME}'s answer was not readable")
    # Each item is {"deploy": {...}, "cursor": ...}
    found = [d["deploy"] for d in deploys if isinstance(d, dict) and isinstance(d.get("deploy"), dict)]
    return summarize(service, found)
