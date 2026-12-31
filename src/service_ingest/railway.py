"""Railway: a service's recent deployments, through Railway's public GraphQL API.

One read-only query (deployments, plus the service's name) with a project token, sent in the
Project-Access-Token header. A project token is Railway's narrowest: it reaches one environment
of one project. Railway has no read-only token, so this module sends nothing but that query.
"""
import re

import httpx

from src.service_ingest.base import Fact, IngestError, ServiceRead, iso, request_json, short_sha, text

URL = "https://backboard.railway.com/graphql/v2"
NAME = "Railway"
DEPLOYMENTS = 10
QUERY = """
query ApexServiceRead($projectId: String!, $environmentId: String!, $serviceId: String!) {
  service(id: $serviceId) { name }
  deployments(first: %d, input: {projectId: $projectId, environmentId: $environmentId,
                                  serviceId: $serviceId}) {
    edges { node { id status createdAt staticUrl meta } }
  }
}
""" % DEPLOYMENTS

# Railway's deployment statuses, by what they mean for the service
LIVE = {"SUCCESS", "SLEEPING"}  # running (a sleeping one wakes on the next request)
UNDERWAY = {"QUEUED", "WAITING", "INITIALIZING", "BUILDING", "DEPLOYING", "NEEDS_APPROVAL"}
FAILED = {"FAILED", "CRASHED"}


def dashboard_url(project_id: str, environment_id: str, service_id: str) -> str:
    return (f"https://railway.com/project/{project_id}/service/{service_id}"
            f"?environmentId={environment_id}")


def _deploy_fact(label: str, node: dict) -> Fact:
    meta = node.get("meta") if isinstance(node.get("meta"), dict) else {}
    sha = short_sha(meta.get("commitHash"))
    message = text(meta.get("commitMessage"), 120)
    status = text(node.get("status"), 20) or "?"
    value = " ".join(part for part in (status, sha, message) if part)
    return Fact(label=label, value=value, at=iso(node.get("createdAt")))


def summarize(nodes: list[dict], name: str | None, url: str) -> ServiceRead:
    """What the newest deployments say about the service."""
    if not nodes:
        return ServiceRead(status="no deployments", health="unknown", name=name, url=url,
                           note="Railway lists no deployments for this service.")
    latest = nodes[0]
    status = text(latest.get("status"), 20) or "UNKNOWN"
    # One that crashed had taken the place of those before it: they serve nobody any more
    crashed = next((i for i, n in enumerate(nodes) if n.get("status") == "CRASHED"), len(nodes))
    live = next((n for n in nodes[:crashed] if n.get("status") in LIVE), None)
    facts = []
    if live is not None:
        facts.append(_deploy_fact("Live", live))
    if latest is not live:
        facts.append(_deploy_fact("Latest", latest))
    if status == "CRASHED" or (live is None and (status in FAILED or status not in UNDERWAY)):
        # The running one crashed, or nothing in the recent ones is running
        health = "bad"
    elif status in FAILED or (status in UNDERWAY and live is None):
        health = "warn"  # a deploy failed with an older one still live, or the first is building
    else:
        health = "good"
    site = text(latest.get("staticUrl") or (live or {}).get("staticUrl"), 200)
    if site:
        # A link only to Railway's own address for the service; anything else shows as text
        own = re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+up\.railway\.app", site)
        facts.append(Fact(label="Site", value=site, url=f"https://{site}" if own else None))
    return ServiceRead(status=status, health=health, name=name, url=url, facts=facts)


async def read(client: httpx.AsyncClient, token: str, project_id: str, environment_id: str,
               service_id: str) -> ServiceRead:
    body = await request_json(
        client, NAME, "POST", URL, headers={"Project-Access-Token": token},
        json={"query": QUERY, "variables": {"projectId": project_id,
                                            "environmentId": environment_id,
                                            "serviceId": service_id}})
    if not isinstance(body, dict):
        raise IngestError(f"{NAME}'s answer was not readable")
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    deployments = data.get("deployments")
    if not isinstance(deployments, dict):
        # Railway answers 200 with errors for a token it refuses: never its words, they may
        # quote the query
        if body.get("errors"):
            raise IngestError(f"{NAME} refused the query: check the project token and the "
                              "project, environment and service ids")
        raise IngestError(f"{NAME}'s answer was not readable")
    edges = deployments.get("edges")
    if not isinstance(edges, list):
        raise IngestError(f"{NAME}'s answer was not readable")
    nodes = [e["node"] for e in edges if isinstance(e, dict) and isinstance(e.get("node"), dict)]
    service = data.get("service") if isinstance(data.get("service"), dict) else {}
    return summarize(nodes, text(service.get("name"), 100),
                     dashboard_url(project_id, environment_id, service_id))
