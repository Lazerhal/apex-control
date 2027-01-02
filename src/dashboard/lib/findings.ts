// The Findings page's data and the pure helpers it uses (tested in tests/findings.test.mjs).
// Findings are Oracle's recommendations (the recommendations table). Sentinel's findings
// ingestor writes them hourly from Sentry, Plausible and PostHog (src/findings_ingest) once
// those are set up, Oracle's daily look (src/daily_findings.py) from everything else, and
// src/kill_score.py adds findings as well. The page must read well empty.

export type FindingProject = {
  id: string;
  apex_id: string;
  key: string | null;
  name: string;
};

export type Finding = {
  id: string;
  project_id: string;
  generated_at: string | null;
  type: string;
  severity: string;
  title: string;
  rationale: string;
  supporting_signals: string[] | null;
  estimated_effort: string | null;
  expected_benefit: string | null;
  suggested_action: string | null;
  status: string | null; // null counts as new
  reviewed_at: string | null;
  created_at: string | null;
  updated_at: string | null;
  project: FindingProject;
};

// The same order the API sorts by; any other severity comes after these
export const SEVERITY_ORDER = ['critical', 'high', 'medium', 'low'];
// The same statuses as FINDING_STATUSES in src/api/schemas.py (checked in the tests)
export const STATUSES = ['new', 'reviewed', 'accepted', 'rejected', 'in-progress', 'done'];
export const CLOSED_STATUSES = ['rejected', 'done'];
// The kinds of finding in APEX_MARKDOWN_SCHEMA.md; others may still arrive
export const TYPES = [
  'bug-fix', 'ux-improvement', 'performance', 'cost-reduction', 'traffic-opportunity',
  'monetisation', 'reuse-suggestion', 'doc-fix', 'experiment', 'kill-score', 'security',
];

export const SEVERITY_COLORS: Record<string, string> = {
  critical: '#EF4444',
  high: '#F59E0B',
  medium: '#3B82F6',
  low: '#6B7280',
};

export const STATUS_COLORS: Record<string, string> = {
  new: '#8B5CF6',
  reviewed: '#3B82F6',
  accepted: '#10B981',
  'in-progress': '#F59E0B',
  rejected: '#6B7280',
  done: '#10B981',
};

export function severityRank(severity: string): number {
  const n = SEVERITY_ORDER.indexOf(severity);
  return n === -1 ? SEVERITY_ORDER.length : n;
}

// A finding with no status has not been looked at, so it is new
export function statusOf(finding: Pick<Finding, 'status'>): string {
  return finding.status ?? 'new';
}

export function isClosed(finding: Pick<Finding, 'status'>): boolean {
  return CLOSED_STATUSES.includes(statusOf(finding));
}

// The short label for a finding's project: its key, or its APEX id when it has no key
export function projectLabel(project: FindingProject): string {
  return project.key || project.apex_id;
}

function time(value: string | null): number {
  const t = value ? Date.parse(value) : NaN;
  return Number.isNaN(t) ? -Infinity : t;
}

// Larger first; works with -Infinity, where subtracting would not
function descending(a: number, b: number): number {
  return a > b ? -1 : a < b ? 1 : 0;
}

// The API's order: most severe first, then newest generated (undated last), then newest
// stored; the id settles ties so the order never jumps
export function sortFindings<T extends Pick<Finding, 'severity' | 'generated_at' | 'created_at' | 'id'>>(findings: T[]): T[] {
  return [...findings].sort((a, b) =>
    severityRank(a.severity) - severityRank(b.severity)
    || descending(time(a.generated_at), time(b.generated_at))
    || descending(time(a.created_at), time(b.created_at))
    || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
}

export type FindingFilter = {
  project?: string; // a project label from projectLabel, or 'all'
  severity?: string; // a severity, or 'all'
  type?: string; // a type, or 'all'
  search?: string; // words to find in the title, rationale, suggested action or signals
};

export function filterFindings(findings: Finding[], filter: FindingFilter): Finding[] {
  const words = (filter.search ?? '').toLowerCase().split(/\s+/).filter(Boolean);
  return findings.filter(f => {
    if (filter.project && filter.project !== 'all' && projectLabel(f.project) !== filter.project) return false;
    if (filter.severity && filter.severity !== 'all' && f.severity !== filter.severity) return false;
    if (filter.type && filter.type !== 'all' && f.type !== filter.type) return false;
    if (words.length) {
      const text = [f.title, f.rationale, f.suggested_action ?? '', ...(f.supporting_signals ?? [])]
        .join(' ').toLowerCase();
      if (!words.every(w => text.includes(w))) return false;
    }
    return true;
  });
}

export type FindingCounts = {
  total: number;
  open: number;
  new: number;
  urgent: number; // open and critical or high
  closed: number;
};

export function countFindings(findings: Finding[]): FindingCounts {
  const counts: FindingCounts = { total: findings.length, open: 0, new: 0, urgent: 0, closed: 0 };
  for (const f of findings) {
    if (isClosed(f)) {
      counts.closed += 1;
      continue;
    }
    counts.open += 1;
    if (statusOf(f) === 'new') counts.new += 1;
    if (f.severity === 'critical' || f.severity === 'high') counts.urgent += 1;
  }
  return counts;
}

export type MarkAction = { label: string; status: string };

// The buttons a finding offers, in the order shown. A status this page does not know counts
// as open, so it can still be accepted or rejected. Any finding that is not new can be marked
// new again, which clears when it was reviewed.
export function markActions(finding: Pick<Finding, 'status'>): MarkAction[] {
  const actions = statusActions(finding);
  return statusOf(finding) === 'new' ? actions : [...actions, { label: 'Mark new', status: 'new' }];
}

function statusActions(finding: Pick<Finding, 'status'>): MarkAction[] {
  switch (statusOf(finding)) {
    case 'new':
      return [{ label: 'Accept', status: 'accepted' }, { label: 'Reject', status: 'rejected' },
        { label: 'Mark reviewed', status: 'reviewed' }];
    case 'accepted':
      return [{ label: 'Start', status: 'in-progress' }, { label: 'Mark done', status: 'done' },
        { label: 'Reject', status: 'rejected' }];
    case 'in-progress':
      return [{ label: 'Mark done', status: 'done' }];
    case 'rejected':
    case 'done':
      return [{ label: 'Reopen', status: 'reviewed' }];
    default: // reviewed, or a status this page does not know
      return [{ label: 'Accept', status: 'accepted' }, { label: 'Reject', status: 'rejected' }];
  }
}

export type ProjectChoice = { label: string; key: string | null; parked?: boolean };

// One filter chip per live project, from the projects list, so a project shows even when
// none of its findings is loaded. Only a project with a key can be filtered by the API. A parked
// one is marked: the page offers it only with Show parked on
export function projectChoices(projects: { key?: string | null; apex_id: string; stage?: string }[]): ProjectChoice[] {
  const seen = new Map<string, ProjectChoice>();
  for (const p of projects) {
    const label = p.key || p.apex_id;
    if (!seen.has(label)) {
      seen.set(label, { label, key: p.key || null, ...(p.stage === 'parked' && { parked: true }) });
    }
  }
  return Array.from(seen.values()).sort((a, b) => a.label.localeCompare(b.label));
}

// The project labels found on the findings themselves, for when the projects list is not loaded
export function projectOptions(findings: Finding[]): string[] {
  return Array.from(new Set(findings.map(f => projectLabel(f.project)))).sort();
}

// The known severities, then any others present, most severe first
export function severityOptions(findings: Finding[]): string[] {
  return Array.from(new Set([...SEVERITY_ORDER, ...findings.map(f => f.severity)]))
    .sort((a, b) => severityRank(a) - severityRank(b) || a.localeCompare(b));
}

// The types present, in the schema's order, then any others alphabetically
export function typeOptions(findings: Finding[]): string[] {
  const rank = (t: string) => { const n = TYPES.indexOf(t); return n === -1 ? TYPES.length : n; };
  return Array.from(new Set(findings.map(f => f.type)))
    .sort((a, b) => rank(a) - rank(b) || a.localeCompare(b));
}

// The query string for GET /api/findings. project is a project key such as APX; 'all' or
// nothing leaves that filter off.
export function findingQuery(params: {
  includeClosed?: boolean;
  includeParked?: boolean;
  limit?: number;
  project?: string | null;
  severity?: string;
}): string {
  const q = new URLSearchParams();
  if (params.includeClosed) q.set('include_closed', 'true');
  if (params.includeParked) q.set('include_parked', 'true');
  if (params.project && params.project !== 'all') q.set('project', params.project);
  if (params.severity && params.severity !== 'all') q.set('severity', params.severity);
  if (params.limit) q.set('limit', String(params.limit));
  const s = q.toString();
  return s ? `?${s}` : '';
}

export function markPath(finding: Pick<Finding, 'id'>): string {
  return `/api/findings/${encodeURIComponent(finding.id)}`;
}

// The words shown when marking fails: a 404 means the finding or its project is gone
export function markError(title: string, status: number | null): string {
  if (status === 404) return `"${title}" is no longer there; the list has been refreshed.`;
  return `Could not update "${title}".`;
}

// How long ago, in the largest whole unit, for a finding's date
export function ago(value: string | null, now: number = Date.now()): string {
  const t = time(value);
  if (t === -Infinity) return 'date unknown';
  const minutes = Math.max(0, Math.floor((now - t) / 60_000));
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} h ago`;
  return `${Math.floor(hours / 24)} d ago`;
}

// GET /api/findings/check: how Sentinel's hourly findings check last went (src/findings_ingest)
export type FindingsCheckSource = { on: boolean; count: number };
export type FindingsCheck = {
  enabled: boolean;
  last_run: string | null;
  // ok, failed, running, missed, interrupted, skipped (nothing was set up then); null: never ran.
  // last_run is when the last run that read something ended
  last_result: string | null;
  previous_result?: string | null; // while running: how the run before ended (ok, failed, missed, interrupted)
  next_run: string | null;
  sentry: FindingsCheckSource;
  plausible: FindingsCheckSource;
  posthog?: FindingsCheckSource; // missing from an API older than the PostHog reader
};

// Whether any source is set up, so the check reads something
function anySource(check: FindingsCheck): boolean {
  return check.sentry.on || check.plausible.on || Boolean(check.posthog?.on);
}

// A time of day, with the day when it is not today, in the viewer's time zone (or timeZone)
export function clockTime(value: string | null, now: number = Date.now(), timeZone?: string): string | null {
  const t = time(value);
  if (t === -Infinity) return null;
  const day = (ms: number) => new Date(ms).toLocaleDateString('en-US', { timeZone });
  const options: Intl.DateTimeFormatOptions = { hour: 'numeric', minute: '2-digit', timeZone };
  if (day(t) !== day(now)) Object.assign(options, { month: 'short', day: 'numeric' });
  return new Date(t).toLocaleString('en-US', options);
}

function plural(n: number, word: string): string {
  return `${n} ${word}${n === 1 ? '' : 's'}`;
}

// How long past its time a check may start before the page calls it overdue: the scheduler may be
// a few minutes late, as after the PC woke up
const OVERDUE_MS = 15 * 60 * 1000;

// The next check's time has long passed: the scheduler may not be running. A run going now
// doesn't change that: the scheduler moves next_run on as it starts a run, so a "running" record
// with next_run long past was left by a run that ended without being written down.
function overdue(check: FindingsCheck, now: number): boolean {
  const next = time(check.next_run);
  return next !== -Infinity && next < now - OVERDUE_MS;
}

// How a run can end that leaves findings possibly missing
const TROUBLE_BEFORE = ['failed', 'missed', 'interrupted'];

// What the empty Findings page says about the hourly check: its last run first, then what it
// reads. Never claims "nothing new to report" unless the last run went well. ("New": findings
// closed earlier may still be what the check sees.)
export function checkLines(check: FindingsCheck, now: number = Date.now(), timeZone?: string): string[] {
  const sources: string[] = [];
  if (check.sentry.on) sources.push(`Sentry (${plural(check.sentry.count, 'project')}, errors in the last 24 hours)`);
  if (check.plausible.on) sources.push(`Plausible (${plural(check.plausible.count, 'site')}, this week against the week before; under 50 visitors the week before gives no finding)`);
  if (check.posthog?.on) sources.push(`PostHog (${plural(check.posthog.count, 'project')}, the app funnel this week against the week before; under 50 page views the week before gives no finding)`);
  if (!check.enabled) return ['The hourly findings check is off (FINDINGS_INGEST=false).'];
  if (!sources.length) return ['Sentry, Plausible and PostHog are not set up yet, so nothing is checked.'];
  const last = clockTime(check.last_run, now, timeZone);
  const next = clockTime(check.next_run, now, timeZone);
  const when = last ? ` ${last} (${ago(check.last_run, now)})` : '';
  const listed = sources.length > 1 ? `${sources.slice(0, -1).join(', ')} and ${sources[sources.length - 1]}` : sources[0];
  const reads = `It reads ${listed}.`;
  // An overdue check comes first, and the last run's result isn't told as if it were current
  if (overdue(check, now)) {
    return [`The check due ${next} has not run, so the scheduler may be stopped.${last ? ` The last one ended${when}.` : ''}`, reads];
  }
  let first: string;
  switch (check.last_result) {
    case 'ok':
      first = last ? `Last checked ${last} (${ago(check.last_run, now)}): nothing new to report.` : 'Last check went well: nothing new to report.';
      break;
    case 'failed':
      first = `The last check failed${when}. The supervisor has the details; findings may be missing until it runs again.`;
      break;
    case 'running':
      first = check.previous_result === 'failed' ? `Checking now. The one before failed${when}; findings may be missing until this one ends.`
        : TROUBLE_BEFORE.includes(check.previous_result ?? '') ? `Checking now. The one before was ${check.previous_result}; findings may be missing until this one ends.`
          : !last ? 'Checking now, for the first time.'
            : `Checking now. The one before ended${when}.`;
      break;
    case 'skipped':
      first = 'The last run read nothing because no source was set up then, so nothing has been checked since.';
      break;
    case 'missed':
    case 'interrupted':
      first = `The last check was ${check.last_result}${last ? `; the one before ended${when}` : ''}.`;
      break;
    default:
      first = 'The hourly check has not run yet.';
  }
  if (next) first += ` Next check ${next}.`;
  return [first, reads];
}

// The line to show above a list of findings when the latest check did not finish, so findings
// that may be missing or out of date never read as up to date. null when the check is fine.
// While a run is going, the warning stays when the run before it failed, was missed or was cut
// off (previous_result).
export function checkProblem(check: FindingsCheck | null, now: number = Date.now(), timeZone?: string): string | null {
  if (!check || !check.enabled || !anySource(check)) return null;
  if (overdue(check, now)) return checkLines(check, now, timeZone)[0];
  const troubleBefore = check.last_result === 'running' && TROUBLE_BEFORE.includes(check.previous_result ?? '');
  // A skipped run read nothing, so a list shown after it may be out of date too
  if (!troubleBefore && ![...TROUBLE_BEFORE, 'skipped'].includes(check.last_result ?? '')) return null;
  const line = checkLines(check, now, timeZone)[0];
  // A failed run's line already says findings may be missing
  return check.last_result === 'missed' || check.last_result === 'interrupted'
    ? `${line} New or changed findings may be missing.` : line;
}

// GET /api/findings/daily: Oracle's newest daily list (src/daily_findings.py), null until the first
export type DailyProof = { source: string; text: string; at: string | null }; // at null: APEX's own records
export type DailyPick = {
  finding_id: string;
  project: FindingProject;
  severity: string;
  type: string;
  title: string;
  why: string;
  said: string | null; // why, in the local model's words, checked against the evidence
  step: string | null;
  evidence: DailyProof[];
  new: boolean;
  status: string; // as it is now
};
export type DailySource = { source: string; why: string; projects: string[]; set_up: boolean };
export type DailyList = {
  day: string; // 2026-12-31, in APEX's time zone
  written_at: string;
  picks: DailyPick[];
  still_open: number;
  skipped: DailySource[];
  model: string | null;
};

// The section's title: a list of an earlier day says so, since what it names may be over
export function dailyTitle(list: Pick<DailyList, 'day' | 'written_at'>, now: number = Date.now(), timeZone?: string): string {
  const day = (ms: number) => new Date(ms).toLocaleDateString('en-US', { timeZone });
  const written = time(list.written_at);
  if (written !== -Infinity && day(written) === day(now)) return "Today's findings";
  const [year, month, date] = list.day.split('-').map(Number);
  const named = new Date(Date.UTC(year, month - 1, date))
    .toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' });
  return `Findings of ${named}`;
}

// What an evidence line rests on: "GA4, read 3 h ago"
export function proofLabel(proof: DailyProof, now: number = Date.now()): string {
  return proof.at ? `${proof.source}, read ${ago(proof.at, now)}` : proof.source;
}

function skippedLine(s: DailySource): string {
  return `${s.source}${s.projects.length ? ` for ${s.projects.join(', ')}` : ''}: ${s.why}`;
}

// What the look could not read (something is wrong), and what isn't set up (nothing is)
export function dailySkipped(list: Pick<DailyList, 'skipped'>): { unread: string[]; notSetUp: string[] } {
  return {
    unread: list.skipped.filter(s => s.set_up).map(skippedLine),
    notSetUp: list.skipped.filter(s => !s.set_up).map(skippedLine),
  };
}
