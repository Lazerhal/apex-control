"""Sentinel's findings ingestor: Sentry errors, Plausible traffic and PostHog's app funnel,
turned into findings.

Every hour (the findings-ingest job in src/scheduler/jobs.py) it reads, read only:

- **Sentry** (sentry.py): the unresolved issues of each Sentry project in SENTRY_PROJECTS that
  had events in the last 24 hours. Each becomes one finding of type bug-fix, ranked by how bad
  and how widespread it is.
- **Plausible** (plausible.py): each site in PLAUSIBLE_SITES, its last 7 whole days against the
  7 before. A big fall or rise in visitors, or a jump in the bounce rate, becomes a finding.
- **PostHog** (posthog.py): each project in POSTHOG_PROJECTS, the app's funnel events (page
  views, plans made, upgrade prompts, checkouts started) over the same two weeks. Page views or
  plans that all but stop, a big fall or rise in plans, or fewer prompts leading to checkout
  become a finding.

store.py writes them into the recommendations table, which the Findings page, /recommend, the
Reports page and the weekly counts already read. A finding is made once: the next runs update
its numbers, and never touch its status, unless Hunter marked it done and the error came back.
A finding Hunter rejected is left alone for good.

Either source is off until its settings are there, and then the other still runs. Run once by
hand, without waiting for the job (--dry-run writes nothing and prints what it would):

    .venv/bin/python -m src.findings_ingest --dry-run
"""
