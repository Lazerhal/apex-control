"""The findings-ingest job and the hand run: read Sentry, Plausible and PostHog, then save the
findings.

A source that is not set up is skipped without a word. One that is set up and fails (a Sentry
project, a Plausible site or a PostHog project that could not be read) still lets everything else
be read and saved; then the job fails, naming what failed, so the supervisor says so.
"""
import argparse
import asyncio
import logging
from collections.abc import Container
from datetime import datetime, timezone

import httpx

from src.config import get_settings
from src.findings_ingest import plausible, posthog, sentry
from src.findings_ingest.sources import Draft, SourceError
from src.findings_ingest.store import removed_keys, save

logger = logging.getLogger(__name__)


def is_set_up(settings) -> bool:
    return settings.findings_ingest and (settings.sentry_ready or settings.plausible_ready
                                         or settings.posthog_ready)


async def read_all(settings, client: httpx.AsyncClient | None = None,
                   now: datetime | None = None, skip: Container[str] = ()
                   ) -> tuple[list[Draft], dict, list[str], list[tuple[str, str]], list[str]]:
    """Every finding the sources give, how many projects and sites each read, what failed, what
    was read whole (store.save's covered) and the project keys read (store.save's keys_read).
    skip: the keys of the APEX projects nothing is read for."""
    now = now or datetime.now(timezone.utc)
    own = client is None
    client = client or httpx.AsyncClient(follow_redirects=False)
    # PostHog's time budget counts from here, so Sentry and Plausible's time is in it too
    started = posthog.monotonic()
    try:
        found = {"sentry": await sentry.read(client, settings, now, skip=skip),
                 "plausible": await plausible.read(client, settings, now, skip=skip),
                 "posthog": await posthog.read(client, settings, now, started=started, skip=skip)}
    finally:
        if own:
            await client.aclose()
    drafts = [d for read in found.values() for d in read.drafts]
    errors = [e for read in found.values() for e in read.errors]
    covered = [c for read in found.values() for c in read.covered]
    keys = [k for read in found.values() for k in read.keys]
    return drafts, {name: read.read for name, read in found.items()}, errors, covered, keys


async def ingest(db, settings=None, client: httpx.AsyncClient | None = None,
                 now: datetime | None = None) -> dict:
    settings = settings or get_settings()
    removed = await removed_keys(db)
    await db.commit()  # no transaction stays open while the services answer
    drafts, read, errors, covered, keys = await read_all(settings, client, now, skip=removed)
    counts = await save(db, drafts, now, covered, keys)
    if counts["unknown_projects"]:
        errors.append("no live project with the key " + ", ".join(counts["unknown_projects"])
                      + " (SENTRY_PROJECTS, PLAUSIBLE_SITES or POSTHOG_PROJECTS)")
    return {**counts, "read": read, "errors": errors}


async def run_job() -> str | None:
    settings = get_settings()
    if not is_set_up(settings):
        return "skipped"  # src.scheduler.jobs.SKIPPED: the page then won't call it a check
    from src.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        counts = await ingest(db, settings)
    if counts["errors"]:
        raise SourceError("Findings ingestor: " + "; ".join(counts["errors"]))
    if counts["made"] or counts["reopened"]:
        logger.info("Findings ingestor: %s", counts)


async def _main(argv=None) -> None:
    parser = argparse.ArgumentParser(prog="python -m src.findings_ingest",
                                     description="Read Sentry, Plausible and PostHog into findings "
                                                 "once.")
    parser.add_argument("--dry-run", action="store_true",
                        help="read and print the findings, write nothing")
    args = parser.parse_args(argv)
    settings = get_settings()
    if not settings.findings_ingest:
        print("FINDINGS_INGEST is false: nothing is read.")
        return
    print(f"Sentry: {'on' if settings.sentry_ready else 'off'} "
          f"({len(settings.sentry_project_list)} project(s) in SENTRY_PROJECTS, "
          f"token {'set' if settings.sentry_token else 'not set'})")
    print(f"Plausible: {'on' if settings.plausible_ready else 'off'} "
          f"({len(settings.plausible_site_list)} site(s) in PLAUSIBLE_SITES, URL "
          f"{'set' if settings.plausible_url else 'not set'}, key "
          f"{'set' if settings.plausible_key else 'not set'})")
    print(f"PostHog: {'on' if settings.posthog_ready else 'off'} "
          f"({len(settings.posthog_project_list)} project(s) in POSTHOG_PROJECTS, key "
          f"{'set' if settings.posthog_key else 'not set'})")
    if not is_set_up(settings):
        return
    if args.dry_run:
        from src.db.session import AsyncSessionLocal
        async with AsyncSessionLocal() as db:
            removed = await removed_keys(db)
        drafts, read, errors, _, _ = await read_all(settings, skip=removed)
        print(f"Read {read['sentry']} Sentry project(s), {read['plausible']} Plausible site(s) "
              f"and {read['posthog']} PostHog project(s).")
        for d in drafts:
            print(f"  {d.project_key} {d.severity:<8} {d.type:<19} {d.title}")
        print(f"{len(drafts)} finding(s) would be made or updated. Nothing was written.")
    else:
        from src.db.session import AsyncSessionLocal
        async with AsyncSessionLocal() as db:
            counts = await ingest(db, settings)
        read, errors = counts["read"], counts["errors"]
        print(f"Read {read['sentry']} Sentry project(s), {read['plausible']} Plausible site(s) "
              f"and {read['posthog']} PostHog project(s): {counts['made']} finding(s) made, {counts['updated']} updated, "
              f"{counts['reopened']} reopened, {counts['unchanged']} unchanged, "
              f"{counts['quieted']} marked quiet, "
              f"{counts['left']} left as Hunter marked them.")
    for error in errors:
        print(f"Failed: {error}")
    if errors:
        raise SystemExit(1)


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    asyncio.run(_main())
