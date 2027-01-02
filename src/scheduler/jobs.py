"""The scheduled jobs. To add one, add a JobSpec to JOBS; to drop one, remove it.

Only the times are stored in the database, never the code: a job is looked up here by its id each
time it runs.
"""
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import tzinfo

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from src.forge_rules import DEFAULT_MODULE

HEARTBEAT = "heartbeat"


# What a job's run returns when it had nothing to do (nothing set up): the run is recorded as
# skipped, not ok, and last_run stays at the last run that did its work
SKIPPED = "skipped"


class StillFailing(Exception):
    """Raised by a job that fails for nothing but what an earlier run of it already failed for: the
    run is recorded as failed, for the supervisor, but sends no second job.failed event."""


@dataclass(frozen=True)
class JobSpec:
    id: str  # keep it: the stored times hang on it
    name: str
    description: str
    trigger: Callable[[tzinfo], CronTrigger | IntervalTrigger]  # gets APEX_TIMEZONE
    run: Callable[[], Awaitable[str | None]]  # SKIPPED, or None
    timeout_seconds: int
    # How late it may still start after APEX was down. None: however late
    grace_seconds: int | None = None
    module: str = DEFAULT_MODULE
    # No event for a run that went well, for jobs that run many times a day
    quiet: bool = False


async def heartbeat() -> None:
    """Nothing to do: that the run gets recorded is the point."""


async def grok_reviews() -> None:
    from src.grok_auto_review import review_new_commits
    await review_new_commits()


async def grok_learning() -> None:
    from src.grok_lessons import learn
    await learn()


async def sync_documents() -> None:
    from src.scribe.sync import sync_all  # here, so that the list of jobs loads without Scribe
    await sync_all()


async def doc_freshness() -> None:
    from src.scribe.freshness import run_job
    await run_job()


async def write_handoffs() -> None:
    from src.scribe.handoff import write_handoffs as write
    await write()


async def context_packs() -> str | None:
    from src.scribe.context_pack import pack_all
    return None if await pack_all() else SKIPPED


async def prompt_archive() -> None:
    from src.scribe.prompt_archive import run_job
    await run_job()


async def night_batch() -> None:
    from src.night_batch import run_night_batch
    await run_night_batch()


async def covert_batch() -> None:
    from src.night_batch import start_in_covert
    await start_in_covert()


async def images() -> str:
    from src.images import run_job
    return await run_job()


async def weekly_review() -> str | None:
    from src.weekly_review import run_job
    return await run_job()


async def machine_readings() -> None:
    from src.machine.jobs import take_readings
    await take_readings()


async def fan_check() -> str | None:
    from src.machine.fan_check import run_job
    return await run_job()


async def machine_history() -> None:
    from src.machine.jobs import keep_history
    await keep_history()


async def morpheus_actions() -> None:
    from src.machine.jobs import morpheus_actions
    await morpheus_actions()


async def ups_watch() -> None:
    from src.machine.power import watch
    await watch()


async def github_ingest() -> None:
    from src.github_ingest import run_job
    await run_job()


async def service_ingest() -> None:
    from src.service_ingest.run import run_job
    await run_job()


async def findings_ingest() -> str | None:
    from src.findings_ingest.run import run_job
    return await run_job()


async def kill_scores() -> None:
    from src.kill_score import run_job
    await run_job()


async def ventures_promotion() -> str | None:
    from src.ventures.promotion import run_job
    return await run_job()


async def ventures_newsletter() -> str | None:
    from src.ventures.newsletter import run_job
    return await run_job()


async def ventures_handover() -> str | None:
    from src.ventures.newsletter import run_handover
    return await run_handover()


async def semantic_index() -> str | None:
    from src.semantic.index import run_job
    return await run_job()


async def gpu_backlog() -> str | None:
    from src.gpu_backlog.run import run_job
    return await run_job()


async def site_look() -> str | None:
    from src.site_look import run_job
    return await run_job()


async def forge_look() -> str | None:
    from src.forge_look import run_job
    return await run_job()


async def idea_specs() -> None:
    from src.idea_build import draft_specs
    await draft_specs()


async def idea_scores() -> None:
    from src.idea_score import score_ideas
    await score_ideas()


async def idea_scaffolds() -> None:
    from src import first_build, scaffold
    try:
        await scaffold.run_job()
    finally:  # one that keeps failing doesn't keep the other from running
        await first_build.run_job()


async def project_removals() -> None:
    from src.project_removal import run_job
    await run_job()


async def connector_proposals() -> None:
    from src.connector.proposals import do_approved
    await do_approved()


async def ledger_income() -> None:
    # Every account is read and saved first; then a failed read makes the job fail, so the
    # supervisor says so
    from src.ledger.sync import raise_if_failed, sync_all
    raise_if_failed(await sync_all())


async def scout_scans() -> str | None:
    from src.scout.scans import run_job
    return await run_job()


async def reuse_check() -> None:
    from src.reuse.check import run_job
    await run_job()


async def prototype_scores() -> None:
    from src.prototype_score import run_job
    await run_job()


async def daily_findings() -> str | None:
    from src.daily_findings import run_job
    return await run_job()


async def reuse_suggestions() -> None:
    from src.reuse.suggest import run_job
    await run_job()


async def claude_tokens() -> None:
    from src.ledger.claude_tokens import run_job
    await run_job()


async def ledger_totals() -> None:
    from src.ledger.totals import run_job
    await run_job()


async def credit_watchdog() -> str | None:
    from src.ledger.watchdog import run_job
    return await run_job()


JOBS = (
    JobSpec(
        id=HEARTBEAT, name="Scheduler heartbeat",
        description="Shows the supervisor that scheduled jobs still run.",
        # Also makes the scheduler look at the clock this often, so after the PC has slept the
        # other jobs are at most this late
        trigger=lambda tz: IntervalTrigger(minutes=10, timezone=tz),
        run=heartbeat, timeout_seconds=30, quiet=True),
    JobSpec(
        id="grok-review", name="Grok reviews",
        description="Grok reviews the latest commit of each open PR that has none yet, at most "
                    "GROK_REVIEWS_PER_DAY a day. Off when GROK_AUTO_REVIEW is false.",
        trigger=lambda tz: IntervalTrigger(minutes=5, timezone=tz),
        # Only looks and starts: the reviews run in the background, each with its own limit
        # (REVIEW_LIMIT_SECONDS of grok_auto_review). Seconds, but it may have to wait for the look
        # after a review first: each takes at most LOOK_LIMIT_SECONDS
        run=grok_reviews, timeout_seconds=25 * 60, quiet=True),
    JobSpec(
        id="grok-learn", name="Grok lessons",
        description="Grok reads merged fix PRs and CodeRabbit's points it missed, and proposes "
                    "checks for its future reviews; Hunter approves each one (/grok lessons). At "
                    "most GROK_LESSONS_PER_DAY calls a day. Off when GROK_LEARN is false.",
        # Early, when no one is pushing: a call takes a few minutes, 10 calls well under the limit
        trigger=lambda tz: CronTrigger(hour=5, minute=10, timezone=tz),
        run=grok_learning, timeout_seconds=90 * 60),
    JobSpec(
        id="scribe-sync", name="Project documents",
        description="Reads in changed documents, writes them out again and scores them.",
        trigger=lambda tz: IntervalTrigger(minutes=15, timezone=tz),
        run=sync_documents, timeout_seconds=300, module="scribe", quiet=True),
    JobSpec(
        id="doc-freshness", name="Document freshness",
        description="Compares each active project's documents with its code, and makes a finding "
                    "when the code changed more than a day ago and they didn't.",
        # Reads the checkouts with git, a few seconds a project
        trigger=lambda tz: IntervalTrigger(hours=1, timezone=tz),
        run=doc_freshness, timeout_seconds=600, module="scribe", quiet=True),
    JobSpec(
        id="auto-handoff", name="Automatic handoffs",
        description="Writes a handoff for each project something happened in since its last one.",
        trigger=lambda tz: CronTrigger(hour=23, minute=40, timezone=tz),
        run=write_handoffs, timeout_seconds=600, module="scribe"),
    JobSpec(
        id="context-packs", name="Context packs",
        description="Packs each active project's repo into one file for Claude, and a public "
                    "one for Grok too, kept on this PC. Does nothing until Repomix is installed "
                    "(infra/repomix).",
        # After the handoffs, which go in. A pack takes a few seconds, and at most about 3 minutes
        # (REPOMIX_TIMEOUT_SECONDS): over before the overnight batch
        trigger=lambda tz: CronTrigger(hour=23, minute=55, timezone=tz),
        run=context_packs, timeout_seconds=45 * 60, module="scribe"),
    JobSpec(
        id="prompt-archive", name="Prompt archive",
        description="Archives each merged Forge request: what was asked, what the builder said it "
                    "did (read from its PR), and which model it took. No model is asked.",
        trigger=lambda tz: IntervalTrigger(hours=1, timezone=tz),
        # At most 15 gh calls (READ_LIMIT), 30 s each
        run=prompt_archive, timeout_seconds=600, grace_seconds=30 * 60, module="scribe", quiet=True),
    JobSpec(
        id="night-batch", name="Overnight batch",
        description="Local reviews of open PRs, summaries of what was merged and drafts of missing "
                    "documents, on the local model. Does nothing until NIGHT_BATCH_ENABLED is true.",
        # After the handoffs, before the 3:00 backup. The summaries start no new one after 45
        # minutes; of the drafts at most 6 files a project, 2 tries each
        trigger=lambda tz: CronTrigger(hour=1, minute=30, timezone=tz),
        run=night_batch, timeout_seconds=3 * 3600, grace_seconds=2 * 3600),
    JobSpec(
        id="covert-batch", name="Overnight batch in Covert mode",
        description="Starts the overnight batch when the PC switches to Covert, once for "
                    "each switch; a run going in Covert stops when the PC leaves it. Does nothing "
                    "until NIGHT_BATCH_ENABLED is true; off when NIGHT_BATCH_COVERT is false.",
        trigger=lambda tz: IntervalTrigger(minutes=1, timezone=tz),
        # Only looks and starts: the batch itself runs as the night-batch job, in the background
        run=covert_batch, timeout_seconds=30, grace_seconds=60, quiet=True),
    JobSpec(
        id="weekly-review", name="Weekly review",
        description="Oracle writes up the last seven days and a plan for the next, on the local "
                    "model, for Telegram and the Reports page. Off when WEEKLY_REVIEW is false.",
        # Monday, once the night's own GPU work is over and before the day's begins
        trigger=lambda tz: CronTrigger(day_of_week="mon", hour=7, minute=15, timezone=tz),
        # Two questions to the model, each at most 15 minutes behind other work on the GPU. A
        # PC that was off on Monday still gets its review, up to a day and a half late
        run=weekly_review, timeout_seconds=3600, grace_seconds=36 * 3600, module="oracle"),
    JobSpec(
        id="machine-readings", name="Machine readings",
        description="Reads the GPU, CPU, memory and disks, saves them, and starts and ends "
                    "alerts. Off when MACHINE_MONITOR is false; no alerts when MACHINE_ALERTS is.",
        trigger=lambda tz: IntervalTrigger(minutes=1, timezone=tz),
        # A minute late is no longer this minute's reading
        run=machine_readings, timeout_seconds=50, grace_seconds=60, module="sentinel", quiet=True),
    JobSpec(
        id="fan-check", name="Fan curve check",
        description="Sets each Fan Control profile's temperatures against its targets and suggests "
                    "what to change in its curves. It only suggests. Does nothing until "
                    "APEX_MORPHEUS_KEY is set; off when FAN_CHECK is false.",
        trigger=lambda tz: IntervalTrigger(minutes=15, timezone=tz),
        # One call to the agent, a week of readings and at most a few messages
        run=fan_check, timeout_seconds=120, grace_seconds=10 * 60, module="sentinel", quiet=True),
    JobSpec(
        id="machine-history", name="Machine history",
        description="Keeps each hour of machine readings as one row per sensor, and deletes "
                    "readings, hours and ended alerts past their time.",
        trigger=lambda tz: CronTrigger(minute=5, timezone=tz),
        run=machine_history, timeout_seconds=300, module="sentinel", quiet=True),
    JobSpec(
        id="morpheus-actions", name="Morpheus actions",
        description="Carries out approved requests to the Windows agent (power plan, display, "
                    "fans, RGB). Does nothing until APEX_MORPHEUS_KEY is set.",
        trigger=lambda tz: IntervalTrigger(minutes=1, timezone=tz),
        # Each call waits at most 60 seconds. A round that runs long makes the next one wait
        # (one at a time); what it didn't reach is carried out by the next round
        run=morpheus_actions, timeout_seconds=150, grace_seconds=60, module="core", quiet=True),
    JobSpec(
        id="ups-watch", name="UPS watch",
        description="Reads the UPS, logs power events, and after a power loss runs the safe "
                    "shutdown once the cancel window ends. Reads nothing while UPS_SOURCE is off; "
                    "never shuts down while UPS_SHUTDOWN is false.",
        trigger=lambda tz: IntervalTrigger(seconds=15, timezone=tz),
        # A round is a few seconds; one that runs the flow takes minutes (Scribe 2, docker 3,
        # the agent 1 at most), and the rounds behind it wait (one at a time)
        run=ups_watch, timeout_seconds=600, grace_seconds=30, module="core", quiet=True),
    JobSpec(
        id="github-ingest", name="GitHub ingestor",
        description="Reads commits, open PRs and CI of each project's GitHub repo for the "
                    "Integrations page, with the gh login. Off when GITHUB_INGEST is false.",
        # INTERVAL_MINUTES in src/github_ingest.py. A few gh calls a repo, 30 s each at most
        trigger=lambda tz: IntervalTrigger(minutes=30, timezone=tz),
        run=github_ingest, timeout_seconds=20 * 60, grace_seconds=30 * 60, module="sentinel",
        quiet=True),
    JobSpec(
        id="service-ingest", name="Service ingestors",
        description="Reads each project's Railway and Render deploys, Supabase status and Search "
                    "Console clicks for the Integrations page. Off when SERVICE_INGEST is false; "
                    "each source reads nothing until its settings are set.",
        # INTERVAL_MINUTES in src/service_ingest/run.py. A few calls a target, 20 s each at most
        trigger=lambda tz: IntervalTrigger(minutes=30, timezone=tz),
        run=service_ingest, timeout_seconds=10 * 60, grace_seconds=30 * 60, module="sentinel",
        quiet=True),
    JobSpec(
        id="scout-scans", name="Scout's scans",
        description="At most one scan a day: where a live project's audience is, or what its "
                    "competitors do, each again after SCOUT_SCAN_DAYS. Reads public pages only, as "
                    "their sites allow, and makes at most two findings a scan. Off when SCOUT_SCANS "
                    "is false.",
        # Away from the overnight batch (1:30) and the looks that start at 5:10
        trigger=lambda tz: CronTrigger(hour=4, minute=40, timezone=tz),
        # It begins nothing new after 35 minutes, and is given up after 55 (MOST_SECONDS)
        run=scout_scans, timeout_seconds=3600, grace_seconds=2 * 3600, module="scout", quiet=True),
    JobSpec(
        id="reuse-check", name="Reuse registry",
        description="Puts the known cross-project patterns in the reuse registry, finds where each "
                    "project has one, and checks that what the entries point to is still there. "
                    "Reads each project's main branch on this PC, with git only.",
        trigger=lambda tz: IntervalTrigger(hours=1, timezone=tz),
        # A few seconds for a project whose code changed, almost nothing for the others
        run=reuse_check, timeout_seconds=600, module="oracle", quiet=True),
    JobSpec(
        id="prototype-scores", name="Prototype scorecard",
        description="Finds which projects are new builds (a first commit at most 90 days ago) with "
                    "git only, counts their code and test files, and has the local model put a new "
                    "result into words. Changes no project.",
        trigger=lambda tz: IntervalTrigger(hours=1, timezone=tz),
        # A second for a project whose main branch moved. The model is asked only when a result is
        # another one, for five builds at most (PER_ROUND in src/prototype_score.py)
        run=prototype_scores, timeout_seconds=30 * 60, grace_seconds=30 * 60, module="oracle",
        quiet=True),
    JobSpec(
        id="daily-findings", name="Daily findings",
        description="Looks once a day across everything APEX stores about each project, makes at most a "
                    "few findings with their evidence, and ranks all open ones into the day's list. It "
                    "only suggests. Off when DAILY_FINDINGS is false.",
        # After the kill scores (6:20) and before the morning brief, which lists them
        trigger=lambda tz: CronTrigger(hour=6, minute=30, timezone=tz),
        # Only APEX's own tables are read; the local model is asked three times at most, each about 3
        # minutes and as long a wait for the GPU
        run=daily_findings, timeout_seconds=30 * 60, module="oracle", quiet=True),
    JobSpec(
        id="reuse-suggestions", name="Reuse suggestions",
        description="Suggests what one project has that would help another, as findings on the Reuse "
                    "page: at most five that wait for an answer. By plain rules; the local model only "
                    "puts them in words. It only suggests: no project is changed.",
        # Once a day, so that dismissing one doesn't bring the next within the hour
        trigger=lambda tz: CronTrigger(hour=6, minute=40, timezone=tz),
        # The rules take seconds. The model is asked for 10 minutes at most (wording.py), and an answer
        # that was begun by then takes 4 more at most
        run=reuse_suggestions, timeout_seconds=30 * 60, module="oracle", quiet=True),
    JobSpec(
        id="ledger-income", name="Income",
        description="Reads income from Stripe and Gumroad (read only) for the Costs page and "
                    "/costs. Does nothing until LEDGER_STRIPE_KEYS or LEDGER_GUMROAD_TOKEN is set.",
        trigger=lambda tz: IntervalTrigger(hours=1, timezone=tz),
        # A first read of a busy account pages through a year of records
        run=ledger_income, timeout_seconds=900, module="ledger", quiet=True),
    JobSpec(
        id="claude-tokens", name="Claude Code tokens",
        description="Reads what Claude Code's session logs gained since the last run: tokens per "
                    "project, session and day for the Costs page and /costs (never the prompts "
                    "or code). Off when CLAUDE_USAGE_LOGS is off.",
        trigger=lambda tz: IntervalTrigger(minutes=15, timezone=tz),
        # The first run reads every log there is
        run=claude_tokens, timeout_seconds=900, module="ledger", quiet=True),
    JobSpec(
        id="ledger-totals", name="Ledger totals into the docs",
        description="Writes each project's monthly costs from Ledger's register, and its net "
                    "income where Ledger reads it, into its docs, so the Projects page, the "
                    "dashboard and the Costs page show one figure. A project's costs are left as "
                    "they are while one is still unknown.",
        trigger=lambda tz: IntervalTrigger(hours=1, timezone=tz),
        # A few queries and one docs write a project
        run=ledger_totals, timeout_seconds=300, module="ledger", quiet=True),
    JobSpec(
        id="credit-watchdog", name="Credit watchdog",
        description="Sets each project's paid model spend of the last 30 days against its budget: "
                    "a finding at 50, 80 and 100% with the cheaper models to try, and a Telegram "
                    "message from 80%. Changes no model or key. Off when CREDIT_WATCHDOG is false.",
        trigger=lambda tz: IntervalTrigger(hours=1, timezone=tz),
        # A few queries, and at most one Telegram message a project (10 s each at most)
        run=credit_watchdog, timeout_seconds=300, module="ledger", quiet=True),
    JobSpec(
        id="findings-ingest", name="Findings from Sentry and Plausible",
        description="Turns Sentry errors of the last 24 hours and Plausible's week-on-week "
                    "traffic into findings (read only). Does nothing until SENTRY_TOKEN with "
                    "SENTRY_PROJECTS, or PLAUSIBLE_URL with its key and sites, is set; off when "
                    "FINDINGS_INGEST is false.",
        # One Sentry call a project and two or three Plausible calls a site, 20 s each at most
        trigger=lambda tz: IntervalTrigger(hours=1, timezone=tz),
        run=findings_ingest, timeout_seconds=600, grace_seconds=30 * 60, module="sentinel",
        quiet=True),
    JobSpec(
        id="kill-scores", name="Kill scores",
        description="Scores each project from its work, money, visitors and upkeep, and makes a "
                    "finding for one that may be worth pausing, simplifying or retiring. It only "
                    "suggests: no project is changed.",
        # Early, so that it is there for the day. Only APEX's own tables are read
        trigger=lambda tz: CronTrigger(hour=6, minute=20, timezone=tz),
        run=kill_scores, timeout_seconds=300, module="oracle", quiet=True),
    JobSpec(
        id="ventures-promotion", name="Promotion suggestions",
        description="Has the local model draft how a live project could be promoted, one draft a week "
                    "for each at most. A draft waits for Hunter's OK (outreach, L2) and nothing is sent. "
                    "Waits for another day while APEX is paused or the GPU is held; off when "
                    "VENTURES_PROMOTION is false.",
        trigger=lambda tz: CronTrigger(hour=9, minute=0, timezone=tz),
        # Two answers a project at most, each 185 s (src/llm.py) after its turn on the GPU
        run=ventures_promotion, timeout_seconds=60 * 60, grace_seconds=6 * 3600, quiet=True),
    JobSpec(
        id="ventures-newsletter", name="Newsletter drafts",
        description="Has the local model draft a newsletter issue from what a live project published, one a "
                    "week at most for each with a list in Listmonk. A draft waits for Hunter's OK (outreach, "
                    "L2). Waits for another day while APEX is paused or the GPU is held; off until "
                    "NEWSLETTER_LISTS and Listmonk's key are set.",
        trigger=lambda tz: CronTrigger(hour=9, minute=30, timezone=tz),
        run=ventures_newsletter, timeout_seconds=60 * 60, grace_seconds=6 * 3600, quiet=True),
    JobSpec(
        id="ventures-handover", name="Approved newsletters into Listmonk",
        description="Puts each newsletter issue that Hunter approved in Listmonk as a draft campaign, and tells "
                    "him. It never starts or schedules one. Waits while APEX is paused.",
        trigger=lambda tz: IntervalTrigger(minutes=5, timezone=tz),
        run=ventures_handover, timeout_seconds=300, grace_seconds=300, quiet=True),
    JobSpec(
        id="semantic-index", name="Semantic search index",
        description="Indexes new and changed findings, notes, tasks and other items for semantic "
                    "search, with a local model on the GPU. Stops while the GPU is held (/gpu). "
                    "Does nothing until APEX's Postgres has pgvector; off when SEMANTIC_SEARCH is "
                    "false.",
        trigger=lambda tz: IntervalTrigger(hours=1, timezone=tz),
        # Only what changed. A first run is some hundred calls of about a second; one that is cut
        # off keeps what it did
        run=semantic_index, timeout_seconds=30 * 60, grace_seconds=30 * 60, module="oracle",
        quiet=True),
    JobSpec(
        id="gpu-backlog", name="Nightly GPU backlog",
        description="In the hours of GPU_BACKLOG_HOURS, while nothing else wants the GPU: brings the "
                    "semantic search index up to date, and tests how well the models on this PC do "
                    "APEX's kinds of work. Gives way to games, /gpu, /pause, the overnight batch "
                    "and any other job. Asks Claude too only when GPU_BACKLOG_CLAUDE is true, "
                    "within its limits. Off when GPU_BACKLOG is false.",
        trigger=lambda tz: IntervalTrigger(minutes=10, timezone=tz),
        # A round starts nothing new after 8 minutes. One piece of work is at most 5 questions of 3
        # minutes, or a full index
        run=gpu_backlog, timeout_seconds=40 * 60, grace_seconds=10 * 60, module="ledger", quiet=True),
    JobSpec(
        id="images", name="Image generation",
        description="Goes on with the images that wait, after a hold on the GPU or a restart. Does "
                    "nothing until IMAGE_GENERATION is true.",
        trigger=lambda tz: IntervalTrigger(minutes=1, timezone=tz),
        # Only starts the work, which goes on in the background
        run=images, timeout_seconds=30, grace_seconds=60, quiet=True),
    JobSpec(
        id="site-look", name="Look at the live pages",
        description="Takes a picture of each project's live page, has the vision model on this PC "
                    "look at it, and makes a finding when it looks broken twice. Does nothing until "
                    "LOOK_BROWSER is set; stops while the GPU is held (/gpu).",
        # RUN_SECONDS in src/site_look.py, and the page it is at by then
        trigger=lambda tz: CronTrigger(hour=5, minute=30, timezone=tz),
        run=site_look, timeout_seconds=45 * 60, module="oracle"),
    JobSpec(
        id="forge-look", name="Look at Forge's pages",
        description="Has the vision model on this PC read the pictures the Forge worker took of the "
                    "pages a PR changes, and says on the PR what looks broken. Does nothing until "
                    "FORGE_LOOK_BROWSER is set for the worker; waits while the GPU is held (/gpu).",
        trigger=lambda tz: CronTrigger(minute="3-59/5", timezone=tz),
        # MOST_PER_RUN requests in src/forge_look.py, of MOST_PAGES pictures each
        run=forge_look, timeout_seconds=40 * 60, module="forge", quiet=True),
    JobSpec(
        id="idea-specs", name="Idea specs",
        description="Drafts the build spec of each idea Hunter approved with /build "
                    "(idea.to_spec), or drafts it again with what he wants changed, on the local "
                    "model. Waits while APEX is paused.",
        trigger=lambda tz: IntervalTrigger(minutes=5, timezone=tz),
        # Two specs a round, each a few minutes on the local model at most (llm deadline 185 s,
        # plus a minute's wait for the GPU)
        run=idea_specs, timeout_seconds=600, grace_seconds=10 * 60, quiet=True),
    JobSpec(
        id="idea-scores", name="Idea scores",
        description="Scores each idea on ten factors when it is new or its text changed, on the "
                    "local model; your own values stay. Waits while APEX is paused.",
        trigger=lambda tz: IntervalTrigger(minutes=5, timezone=tz),
        # Three ideas a round, each as long as a spec at most (idea-specs, above)
        run=idea_scores, timeout_seconds=900, grace_seconds=10 * 60, module="oracle", quiet=True),
    JobSpec(
        id="idea-scaffolds", name="Idea scaffolds",
        description="Makes the repo and project of each approved spec Hunter confirmed with /build "
                    "(idea.scaffold), or puts it on GitHub, private, when he confirmed that. Gives "
                    "Forge a project's first build once he approved it. Waits while APEX is paused.",
        trigger=lambda tz: IntervalTrigger(minutes=1, timezone=tz),
        run=idea_scaffolds, timeout_seconds=600, grace_seconds=10 * 60, quiet=True),
    JobSpec(
        id="project-removals", name="Project removals",
        description="Takes a project out of APEX once Hunter approved and confirmed it "
                    "(/project KEY remove). Its data, folder and repo stay. Waits while APEX is paused.",
        trigger=lambda tz: IntervalTrigger(minutes=1, timezone=tz),
        # Only APEX's own tables
        run=project_removals, timeout_seconds=60, grace_seconds=10 * 60, quiet=True),
    JobSpec(
        id="connector-proposals", name="Claude's proposals",
        description="Makes the notes, tasks and change requests that Claude sessions proposed through "
                    "the connector and Hunter approved. Waits while APEX is paused.",
        trigger=lambda tz: IntervalTrigger(minutes=1, timezone=tz),
        run=connector_proposals, timeout_seconds=120, grace_seconds=10 * 60, quiet=True),
)
