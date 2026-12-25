"""Supabase: a project's status (healthy, paused, coming up) and the health of its services.

Only GET /v1/projects/{ref} and GET /v1/projects/{ref}/health, through the Management API, with
a scoped access token (Project admin: Read on the projects read, nothing else) as a bearer token.
"""
import httpx

from src.service_ingest.base import Fact, IngestError, ServiceRead, request_json, text, worst

BASE = "https://api.supabase.com/v1/projects"
NAME = "Supabase"
SERVICES = ("db", "auth", "rest", "storage")

BAD = {"INACTIVE", "PAUSING", "PAUSE_FAILED", "INIT_FAILED", "REMOVED", "GOING_DOWN",
       "RESTORE_FAILED", "ACTIVE_UNHEALTHY"}
HEALTHY = "ACTIVE_HEALTHY"


def status_health(status: str) -> str:
    if status == HEALTHY:
        return "good"
    return "bad" if status in BAD else "warn"


def summarize(project: dict, health: list | None, ref: str) -> ServiceRead:
    status = text(project.get("status"), 30) or "UNKNOWN"
    database = project.get("database") if isinstance(project.get("database"), dict) else {}
    facts = []
    region = text(project.get("region"), 30)
    version = text(database.get("version"), 30)
    if region or version:
        facts.append(Fact(label="Database", value=" ".join(
            p for p in (f"Postgres {version}" if version else None, region) if p)))
    healths = [status_health(status)]
    note = None
    if status == "INACTIVE":
        note = "The project is paused (Supabase pauses free projects after a week without use)."
    if health is None:
        note = note or ("Service health was not read: the token needs Project admin: Read for "
                        "this project.")
    else:
        parts = []
        for item in health:
            if not isinstance(item, dict):
                continue
            name, state = text(item.get("name"), 20), text(item.get("status"), 20)
            if not name or not state:
                continue
            parts.append(f"{name} {'ok' if state == HEALTHY else state.lower()}")
            healths.append("good" if state == HEALTHY else "bad" if state == "UNHEALTHY" else "warn")
        if parts:
            facts.append(Fact(label="Services", value=", ".join(parts)))
    return ServiceRead(status=status, health=worst(*healths), name=text(project.get("name"), 100),
                       url=f"https://supabase.com/dashboard/project/{ref}", facts=facts, note=note)


async def read(client: httpx.AsyncClient, token: str, ref: str) -> ServiceRead:
    headers = {"Authorization": f"Bearer {token}"}
    project = await request_json(client, NAME, "GET", f"{BASE}/{ref}", headers)
    if not isinstance(project, dict):
        raise IngestError(f"{NAME}'s answer was not readable")
    health = None
    if project.get("status") == HEALTHY:
        # A paused project has no services to ask about
        try:
            answer = await request_json(client, NAME, "GET", f"{BASE}/{ref}/health", headers,
                                        params={"services": ",".join(SERVICES)})
        except IngestError as e:
            if "refused the key" not in str(e):
                raise
            # The token may read the project but not its health: noted, the status still counts
        else:
            # Anything but a list (an object, a JSON null) is unreadable, never "not allowed"
            if not isinstance(answer, list):
                raise IngestError(f"{NAME}'s answer was not readable")
            health = answer
    elif project.get("status") is not None:
        health = []  # nothing to read, and nothing missing
    return summarize(project, health, ref)
