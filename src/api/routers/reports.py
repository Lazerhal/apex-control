"""The Reports page: what happened in the last day or week, and each live project's health.

Everything here is worked out on request from what APEX already stores: tasks, Forge change
requests, approvals, events, model calls, Ledger income, findings, machine alerts and the GitHub
ingestor's last read. Nothing is written. Oracle's written weekly review (src/weekly_review.py) is
made from the week's report.
"""
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import and_, case, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.approval_rules import OPEN as APPROVAL_OPEN
from src.api.routers.integrations import github_status
from src.github_ingest import COMMITS_PAGE, repo_name
from src.api.schemas import (
    FINDING_CLOSED_STATUSES, REPORT_PERIODS, ProjectHealth, ReportActivity, ReportChange,
    ReportIncome, ReportIntake, ReportMachine, ReportMoney, ReportPullRequest, ReportResponse,
    ReportShipped, ReportSpend, ReportStuck, ReportTask, TaskBoardProject,
)
from src.db.models import (
    ApprovalRequest, ChangeRequest, DocSyncState, Event, Idea, IncomeRecord, MachineAlert,
    ModelRun, Project, ProjectStage, Recommendation, RepoActivity, ScoutReport, Task, not_parked,
)
from src.db.session import get_db
from src.model_log import ON_A_PLAN

router = APIRouter(prefix="/api/reports", tags=["reports"])

PERIODS = {"day": timedelta(days=1), "week": timedelta(days=7)}
assert tuple(PERIODS) == REPORT_PERIODS

FINISHED_TASK_STATUSES = ("done", "cancelled")
PRIORITY_ORDER = ("critical", "high", "medium", "low", "backlog")
LIST_LIMIT = 20
NEXT_UP_LIMIT = 10
# An open PR untouched this long counts as stuck
STALE_PR_AFTER = timedelta(days=3)
# A project in these stages with no commit for this long is worth a look
QUIET_AFTER = timedelta(days=30)
BUSY_STAGES = ("active-development", "live")
LOW_COMPLETENESS = 50
PARKED = ProjectStage.parked.value


def _ref(p: Project) -> TaskBoardProject:
    return TaskBoardProject(id=p.id, apex_id=p.apex_id, key=p.key, name=p.name)


def _open_task():
    return Task.status.is_(None) | Task.status.not_in(FINISHED_TASK_STATUSES)


def _blocked_task():
    # Never null, so NOT of it is true for every task it does not match
    return ((func.coalesce(Task.status, "") == "blocked")
            | (func.coalesce(func.cardinality(Task.blocked_by), 0) > 0))


def _open_finding():
    return Recommendation.status.is_(None) | Recommendation.status.not_in(FINDING_CLOSED_STATUSES)


def next_up_query():
    """The critical and high tasks that nothing blocks, each with its project."""
    return (select(Task, Project).join(Project, Task.project_id == Project.id)
            .where(Project.deleted_at.is_(None), not_parked(), _open_task(), ~_blocked_task(),
                   Task.priority.in_(("critical", "high"))))


def _rank(column, order):
    return case({name: n for n, name in enumerate(order)}, value=column, else_=len(order))


def _task(t: Task, p: Project) -> ReportTask:
    return ReportTask(id=t.id, title=t.title, priority=t.priority, status=t.status,
                      completed_at=t.completed_at, created_at=t.created_at, project=_ref(p))


def _change(c: ChangeRequest, p: Project) -> ReportChange:
    text = " ".join(c.text.split())
    return ReportChange(id=c.id, key=c.key, text=text[:200], status=c.status, pr_url=c.pr_url,
                        error=(c.error or "")[:300] or None, finished_at=c.finished_at,
                        project=_ref(p))


def project_health(*, stage: str, completeness: int, doc_sync: str | None,
                   freshness_warning: bool, critical_tasks: int, blocked_tasks: int,
                   critical_findings: int, high_findings: int, github: str | None,
                   ci: str | None, last_commit_at: datetime | None, cost_flag: str,
                   now: datetime) -> tuple[str, list[str]]:
    """good, watch or attention, and the reasons in plain words, most serious first."""
    attention, watch = [], []
    if ci == "failure":
        attention.append("CI is failing on the default branch")
    if critical_findings:
        attention.append(f"{critical_findings} critical finding{'s' if critical_findings > 1 else ''} open")
    if doc_sync == "conflict":
        attention.append("its docs and the database disagree")
    if github == "error":
        attention.append("the last GitHub read failed")
    if critical_tasks:
        watch.append(f"{critical_tasks} critical task{'s' if critical_tasks > 1 else ''} open")
    if blocked_tasks:
        watch.append(f"{blocked_tasks} task{'s' if blocked_tasks > 1 else ''} blocked")
    if high_findings:
        watch.append(f"{high_findings} high finding{'s' if high_findings > 1 else ''} open")
    if freshness_warning:
        watch.append("its docs are out of date")
    if stage in BUSY_STAGES and completeness < LOW_COMPLETENESS:
        watch.append(f"its spec is {completeness}% complete")
    if github == "stale":
        watch.append("GitHub has not been read for a while")
    if stage in BUSY_STAGES and last_commit_at is not None and now - last_commit_at > QUIET_AFTER:
        watch.append(f"no commit for {(now - last_commit_at).days} days")
    elif stage in BUSY_STAGES and last_commit_at is None and github in ("ok", "stale"):
        watch.append("no commit seen on its default branch")
    if cost_flag and cost_flag != "healthy":
        watch.append(f"costs flagged {cost_flag}")
    level = "attention" if attention else "watch" if watch else "good"
    return level, attention + watch


async def _projects_health(db: AsyncSession, projects: list[Project],
                           now: datetime) -> list[ProjectHealth]:
    ids = [p.id for p in projects]
    if not ids:
        return []
    tasks = {r.project_id: r for r in (await db.execute(
        select(Task.project_id,
               func.count().label("open"),
               func.count().filter(Task.priority == "critical").label("critical"),
               func.count().filter(_blocked_task()).label("blocked"))
        .where(Task.project_id.in_(ids), _open_task()).group_by(Task.project_id))).all()}
    findings = {r.project_id: r for r in (await db.execute(
        select(Recommendation.project_id,
               func.count().label("open"),
               func.count().filter(Recommendation.severity == "critical").label("critical"),
               func.count().filter(Recommendation.severity == "high").label("high"))
        .where(Recommendation.project_id.in_(ids), _open_finding())
        .group_by(Recommendation.project_id))).all()}
    syncs = {s.project_id: s for s in (await db.execute(
        select(DocSyncState).where(DocSyncState.project_id.in_(ids)))).scalars()}
    repos = {r.project_id: r for r in (await db.execute(
        select(RepoActivity).where(RepoActivity.project_id.in_(ids)))).scalars()}
    out = []
    for p in projects:
        t, f, sync = tasks.get(p.id), findings.get(p.id), syncs.get(p.id)
        gh = github_status(p, repos.get(p.id), now)
        github = None if gh.state == "not_set" else gh.state
        last_commit = gh.last_commit.at if gh.last_commit else None
        level, reasons = project_health(
            stage=p.stage, completeness=p.completeness_score or 0,
            doc_sync=sync.sync_status if sync else None,
            freshness_warning=bool(sync and sync.freshness_warning),
            critical_tasks=t.critical if t else 0, blocked_tasks=t.blocked if t else 0,
            critical_findings=f.critical if f else 0, high_findings=f.high if f else 0,
            github=github, ci=gh.ci, last_commit_at=last_commit,
            cost_flag=p.cost_efficiency_flag or "healthy", now=now)
        out.append(ProjectHealth(
            project=_ref(p), stage=p.stage, health=level, reasons=reasons,
            completeness_score=p.completeness_score or 0,
            doc_sync=sync.sync_status if sync else None,
            doc_freshness_warning=bool(sync and sync.freshness_warning),
            open_tasks=t.open if t else 0, critical_tasks=t.critical if t else 0,
            blocked_tasks=t.blocked if t else 0,
            open_findings=f.open if f else 0,
            urgent_findings=(f.critical + f.high) if f else 0,
            github=github, ci=gh.ci, last_commit_at=last_commit, open_prs=gh.open_pr_count,
            monthly_cost_usd=float(p.monthly_cost_usd or 0),
            monthly_revenue_usd=float(p.monthly_revenue_usd or 0),
            cost_efficiency_flag=p.cost_efficiency_flag or "healthy"))
    rank = {"attention": 0, "watch": 1, "good": 2}
    return sorted(out, key=lambda h: rank[h.health])  # stable: key order within a level


@router.get("", response_model=ReportResponse)
async def get_report(period: str = Query("day", pattern="^(day|week)$"),
                     db: AsyncSession = Depends(get_db)):
    """The last day (24 hours) or week (7 days) up to now, and every live project's health.

    Shipped, money, activity and intake cover the period. Stuck and next up are how things
    stand now. Lists are capped at LIST_LIMIT; the *_count fields count them whole."""
    until = datetime.now(timezone.utc)
    return await report_of(db, period, until - PERIODS[period], until)


async def report_of(db: AsyncSession, period: str, since: datetime, until: datetime) -> ReportResponse:
    """The report from since up to until, which is now. The first query of its transaction. Oracle's
    weekly review asks for a little more than a week when the one before it was written late."""
    in_period = lambda column: and_(column >= since, column <= until)  # noqa: E731
    # Every query below reads one snapshot, so each list agrees with its count
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))

    # A parked project is left out of everything here but the money totals (what it costs is still
    # spent, and the totals agree with Ledger's) and the approvals, which wait for a person's
    # answer whatever the stage. The page names the parked ones
    everyone = (await db.execute(
        select(Project).where(Project.deleted_at.is_(None))
        .order_by(Project.key.is_(None), Project.key, Project.name, Project.id))).scalars().all()
    projects = [p for p in everyone if p.stage != PARKED]
    parked = [p for p in everyone if p.stage == PARKED]
    live = and_(Project.deleted_at.is_(None), not_parked())
    # For rows that may be about no project: those stay
    not_of_parked = lambda project_id: or_(  # noqa: E731
        project_id.is_(None), project_id.not_in([p.id for p in parked]))

    # Shipped: tasks done, Forge requests merged
    done = select(Task, Project).join(Project, Task.project_id == Project.id).where(
        live, Task.status == "done", in_period(Task.completed_at))
    tasks_done_count = await db.scalar(select(func.count()).select_from(done.subquery()))
    tasks_done = [_task(t, p) for t, p in (await db.execute(
        done.order_by(Task.completed_at.desc(), Task.id).limit(LIST_LIMIT))).all()]
    changes = (select(ChangeRequest, Project)
               .join(Project, ChangeRequest.project_id == Project.id)
               .where(ChangeRequest.hidden_at.is_(None)))
    finished_in = in_period(func.coalesce(ChangeRequest.finished_at, ChangeRequest.updated_at))
    merged_query = changes.where(live, ChangeRequest.status == "merged", finished_in)
    merged_count = await db.scalar(select(func.count()).select_from(merged_query.subquery()))
    merged = [_change(c, p) for c, p in (await db.execute(
        merged_query
        .order_by(ChangeRequest.finished_at.desc().nulls_last(), ChangeRequest.id)
        .limit(LIST_LIMIT))).all()]

    # Stuck: blocked tasks, failed Forge requests, waiting approvals, idle PRs, failing CI
    # Stuck is how things stand now, whatever the period: a request that failed last week and
    # was never queued again is still failed
    blocked_query = (select(Task, Project).join(Project, Task.project_id == Project.id)
                     .where(live, _open_task(), _blocked_task()))
    blocked_count = await db.scalar(select(func.count()).select_from(blocked_query.subquery()))
    blocked = [_task(t, p) for t, p in (await db.execute(
        blocked_query.order_by(_rank(Task.priority, PRIORITY_ORDER), Task.created_at, Task.id)
        .limit(LIST_LIMIT))).all()]
    failed_query = changes.where(live, ChangeRequest.status == "failed")
    failed_count = await db.scalar(select(func.count()).select_from(failed_query.subquery()))
    failed = [_change(c, p) for c, p in (await db.execute(
        failed_query.order_by(ChangeRequest.finished_at.desc().nulls_last(), ChangeRequest.id)
        .limit(LIST_LIMIT))).all()]
    pending = (await db.execute(
        select(func.count(), func.min(ApprovalRequest.created_at))
        .where(ApprovalRequest.status.in_(sorted(APPROVAL_OPEN))))).one()
    by_id = {p.id: p for p in projects}
    stale_prs, ci_failing, stale_prs_partial = [], [], False
    # One read per repo, the newest: two projects may share a repo, and a read of a project's
    # previous repo (github_status: waiting) does not count
    repo_reads: dict[str, tuple] = {}
    for row in (await db.execute(select(RepoActivity).where(
            RepoActivity.project_id.in_(list(by_id))))).scalars() if by_id else []:
        p = by_id[row.project_id]
        gh = github_status(p, row, until)
        if gh.state in ("waiting", "unsupported"):
            continue
        if gh.ci == "failure":
            ci_failing.append(_ref(p))
        # Only a read that has succeeded at least once holds data: a project whose first read
        # failed never hides another project's good read of the same repo
        if gh.ok_at is None:
            continue
        repo = (gh.repo or "").lower()
        if repo not in repo_reads or gh.ok_at > repo_reads[repo][0].ok_at:
            repo_reads[repo] = (gh, p)
    # A live project's repo with no good read yet (never read, only failed, or changed since):
    # its commits and PRs are missing, so the totals are lower bounds
    unread = {name.lower() for p in projects
              if (name := repo_name(p.github_repo or "")) is not None} - set(repo_reads)
    stale_prs_partial = bool(unread)
    for gh, p in repo_reads.values():
        # The ingestor keeps the newest PRs only: an older idle one may not be among them
        if gh.open_pr_count_capped or (gh.open_pr_count or 0) > len(gh.open_prs):
            stale_prs_partial = True
        for pr in gh.open_prs:
            if pr.draft or pr.updated_at is None or until - pr.updated_at < STALE_PR_AFTER:
                continue
            stale_prs.append(ReportPullRequest(number=pr.number, title=pr.title,
                                               updated_at=pr.updated_at, url=pr.url,
                                               project=_ref(p)))
    commits_7d, commits_7d_capped = None, False
    if period == "week":
        counts = [gh.commits_7d for gh, _ in repo_reads.values() if gh.commits_7d is not None]
        commits_7d = sum(counts)
        # A repo read stops at one page of commits: past it the sum is at least this many
        commits_7d_capped = bool(unread) or any(n >= COMMITS_PAGE for n in counts)
    stale_prs.sort(key=lambda pr: pr.updated_at)
    order = {p.id: n for n, p in enumerate(projects)}
    ci_failing.sort(key=lambda ref: order[ref.id])

    # Next up: the most urgent open tasks that are not blocked
    next_up = [_task(t, p) for t, p in (await db.execute(
        next_up_query().order_by(_rank(Task.priority, PRIORITY_ORDER), Task.created_at, Task.id)
        .limit(NEXT_UP_LIMIT))).all()]

    # Money: model calls and Ledger income in the period
    # A run on a plan (a subscription) stores its list price, not money spent: kept apart
    on_plan = ModelRun.routing_class == ON_A_PLAN
    spend_rows = (await db.execute(
        select(ModelRun.project_id,
               func.coalesce(func.sum(ModelRun.cost_usd).filter(~on_plan), 0),
               func.coalesce(func.sum(ModelRun.cost_usd).filter(on_plan), 0),
               func.count(), func.count().filter(ModelRun.status == "failed"))
        .where(in_period(ModelRun.created_at)).group_by(ModelRun.project_id))).all()
    spend, model_cost, plan_value, model_calls, model_failures = [], 0.0, 0.0, 0, 0
    for project_id, cost, plan_cost, calls, failures in spend_rows:
        model_cost += float(cost)
        plan_value += float(plan_cost)
        model_calls += calls
        model_failures += failures
        p = by_id.get(project_id)
        if project_id is not None and p is None:
            continue  # a deleted or parked project's calls count in the total only
        spend.append(ReportSpend(project=_ref(p) if p else None, cost_usd=round(float(cost), 6),
                                 calls=calls))
    spend.sort(key=lambda s: (-s.cost_usd, -s.calls))
    income = [ReportIncome(currency=c, gross_minor=int(g), net_minor=int(n), sales=int(s),
                           refunds=int(r))
              for c, g, n, s, r in (await db.execute(
                  select(IncomeRecord.currency,
                         func.coalesce(func.sum(IncomeRecord.amount_minor), 0),
                         func.coalesce(func.sum(IncomeRecord.net_minor), 0),
                         func.count().filter(IncomeRecord.kind == "sale"),
                         func.count().filter(IncomeRecord.kind == "refund"))
                  .where(in_period(IncomeRecord.occurred_at))
                  .group_by(IncomeRecord.currency).order_by(IncomeRecord.currency))).all()]
    money = ReportMoney(
        model_cost_usd=round(model_cost, 6), model_plan_usd=round(plan_value, 6),
        model_calls=model_calls,
        model_failures=model_failures, spend_by_project=spend, income=income,
        monthly_cost_usd=float(sum((p.monthly_cost_usd or 0) for p in everyone)),
        monthly_revenue_usd=float(sum((p.monthly_revenue_usd or 0) for p in everyone)))

    # Activity on the event bus: all of it but the parked projects' own
    module_rows = (await db.execute(
        select(Event.module, func.count(), func.count().filter(Event.status == "error"))
        .where(in_period(Event.created_at), not_of_parked(Event.project_id))
        .group_by(Event.module))).all()
    activity = ReportActivity(events=sum(r[1] for r in module_rows),
                              errors=sum(r[2] for r in module_rows),
                              by_module={m: n for m, n, _ in sorted(module_rows,
                                                                     key=lambda r: (-r[1], r[0]))})

    intake = ReportIntake(
        ideas=await db.scalar(select(func.count(Idea.id)).where(
            Idea.deleted_at.is_(None), in_period(Idea.created_at))) or 0,
        findings=await db.scalar(
            select(func.count(Recommendation.id))
            .join(Project, Recommendation.project_id == Project.id)
            .where(live, in_period(func.coalesce(Recommendation.generated_at,
                                                 Recommendation.created_at)))) or 0,
        scout_reports=await db.scalar(select(func.count(ScoutReport.id)).where(
            in_period(ScoutReport.created_at), not_of_parked(ScoutReport.project_id))) or 0,
        approvals_requested=await db.scalar(select(func.count(ApprovalRequest.id)).where(
            in_period(ApprovalRequest.created_at))) or 0)

    alerts = (await db.execute(select(
        func.count().filter(in_period(MachineAlert.started_at)),
        func.count().filter(in_period(MachineAlert.started_at),
                            MachineAlert.severity == "critical"),
        func.count().filter(MachineAlert.ended_at.is_(None))))).one()
    machine = ReportMachine(alerts_started=alerts[0], critical_alerts=alerts[1],
                            open_alerts=alerts[2])

    return ReportResponse(
        period=period, since=since, until=until,
        shipped=ReportShipped(tasks_done=tasks_done, tasks_done_count=tasks_done_count or 0,
                              forge_merged=merged, forge_merged_count=merged_count or 0,
                              commits_7d=commits_7d, commits_7d_capped=commits_7d_capped),
        stuck=ReportStuck(blocked_tasks=blocked, blocked_count=blocked_count or 0,
                          forge_failed=failed, forge_failed_count=failed_count or 0,
                          approvals_pending=pending[0], oldest_pending_approval_at=pending[1],
                          stale_prs=stale_prs[:LIST_LIMIT], stale_pr_count=len(stale_prs),
                          stale_prs_partial=stale_prs_partial,
                          ci_failing=ci_failing),
        next_up=next_up, money=money, activity=activity, intake=intake, machine=machine,
        projects=await _projects_health(db, projects, until),
        parked=[_ref(p) for p in parked])
