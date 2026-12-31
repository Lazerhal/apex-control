// The Reports page's data and the pure helpers it uses (tested in tests/reports.test.mjs).
// GET /api/reports works out the last day or week from what APEX already stores, plus each live
// project's health. GET /api/weekly/reviews gives the reviews Oracle writes every Monday.

export type ReportProject = { id: string; apex_id: string; key: string | null; name: string };

export type ReportTask = {
  id: string;
  title: string;
  priority: string;
  status: string | null;
  completed_at: string | null;
  created_at: string | null;
  project: ReportProject;
};

export type ReportChange = {
  id: string;
  key: string;
  text: string;
  status: string;
  pr_url: string | null;
  error: string | null;
  finished_at: string | null;
  project: ReportProject;
};

export type ReportPullRequest = {
  number: number;
  title: string;
  updated_at: string | null;
  url: string;
  project: ReportProject;
};

export type ProjectHealth = {
  project: ReportProject;
  stage: string;
  health: 'good' | 'watch' | 'attention';
  reasons: string[];
  completeness_score: number;
  doc_sync: string | null;
  doc_freshness_warning: boolean;
  open_tasks: number;
  critical_tasks: number;
  blocked_tasks: number;
  open_findings: number;
  urgent_findings: number;
  github: string | null;
  ci: string | null;
  last_commit_at: string | null;
  open_prs: number | null;
  monthly_cost_usd: number;
  monthly_revenue_usd: number;
  cost_efficiency_flag: string;
};

export type Report = {
  period: 'day' | 'week';
  since: string;
  until: string;
  shipped: {
    tasks_done: ReportTask[];
    tasks_done_count: number;
    forge_merged: ReportChange[];
    forge_merged_count: number;
    commits_7d: number | null;
    // True when a repo's read hit its page size, so commits_7d is a lower bound
    commits_7d_capped: boolean;
  };
  // How things stand now, whatever the period; lists capped at LIST_LIMIT, counts whole
  stuck: {
    blocked_tasks: ReportTask[];
    blocked_count: number;
    forge_failed: ReportChange[];
    forge_failed_count: number;
    approvals_pending: number;
    oldest_pending_approval_at: string | null;
    stale_prs: ReportPullRequest[];
    stale_pr_count: number;
    // True when some repo had more open PRs than were read, so stale PRs may be missing
    stale_prs_partial: boolean;
    ci_failing: ReportProject[];
  };
  next_up: ReportTask[];
  money: {
    model_cost_usd: number; // paid calls only
    model_plan_usd: number; // list price of runs on a plan, not money spent
    model_calls: number;
    model_failures: number;
    spend_by_project: { project: ReportProject | null; cost_usd: number; calls: number }[];
    income: { currency: string; gross_minor: number; net_minor: number; sales: number; refunds: number }[];
    monthly_cost_usd: number;
    monthly_revenue_usd: number;
  };
  activity: { events: number; errors: number; by_module: Record<string, number> };
  intake: { ideas: number; findings: number; scout_reports: number; approvals_requested: number };
  machine: { alerts_started: number; critical_alerts: number; open_alerts: number };
  projects: ProjectHealth[];
  parked: ReportProject[]; // left out of all the above but the money totals
};

// The same periods and levels as REPORT_PERIODS and HEALTH_LEVELS in src/api/schemas.py
export const PERIODS = ['day', 'week'] as const;
export const HEALTH_LEVELS = ['good', 'watch', 'attention'] as const;
// The list cap the API uses; the page says when a list may be longer
export const LIST_LIMIT = 20;

export const HEALTH_COLORS: Record<string, string> = {
  good: '#10B981',
  watch: '#F59E0B',
  attention: '#EF4444',
};

export function projectLabel(project: ReportProject | null): string {
  return project ? project.key || project.apex_id : 'no project';
}

function plural(n: number, one: string, many = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`;
}

// How many things are stuck, counted once each
export function stuckCount(report: Report): number {
  const s = report.stuck;
  return s.blocked_count + s.forge_failed_count + s.stale_pr_count
    + s.ci_failing.length + (s.approvals_pending > 0 ? 1 : 0);
}

// The period in one sentence, for the top of the page
export function headline(report: Report): string {
  const span = report.period === 'day' ? 'In the last day' : 'In the last week';
  const done = report.shipped.tasks_done_count;
  const merged = report.shipped.forge_merged_count;
  const parts = [plural(done, 'task') + ' done'];
  if (merged) parts.push(plural(merged, 'Forge change') + ' merged');
  const stuck = stuckCount(report);
  // With some repos' PRs not all read, none stuck is only none found
  parts.push(stuck ? plural(stuck, 'thing') + ' stuck'
    : report.stuck.stale_prs_partial ? 'nothing stuck found (idle PRs may be missing)' : 'nothing stuck');
  const attention = report.projects.filter(p => p.health === 'attention').length;
  if (attention) parts.push(plural(attention, 'project') + ' need' + (attention === 1 ? 's' : '') + ' attention');
  return `${span}: ${parts.join(', ')}.`;
}

// How many project rows the Money section lists
export const SPEND_ROWS = 6;

// Model spend not in the rows shown: projects past SPEND_ROWS, and parked and deleted projects,
// which the total counts but the rows leave out. 0 when the rows add up to the total
export function otherSpend(m: Report['money']): number {
  const shown = m.spend_by_project.slice(0, SPEND_ROWS).reduce((sum, s) => sum + s.cost_usd, 0);
  const rest = m.model_cost_usd - shown;
  return rest >= 0.00005 ? rest : 0;
}

export function usd(amount: number): string {
  if (!Number.isFinite(amount)) return '$0';
  const abs = Math.abs(amount);
  const digits = abs > 0 && abs < 1 ? 4 : 2;
  return (amount < 0 ? '-$' : '$') + abs.toFixed(digits);
}

// Minor units in their currency, for the currencies Ledger sees (two decimals; yen has none)
// Same list as ZERO_DECIMAL in src/ledger/rules.py (Stripe's zero-decimal currencies)
export const ZERO_DECIMAL = new Set([
  'bif', 'clp', 'djf', 'gnf', 'jpy', 'kmf', 'krw', 'mga', 'pyg', 'rwf', 'ugx', 'vnd', 'vuv',
  'xaf', 'xof', 'xpf',
]);
export function money(minor: number, currency: string): string {
  const code = currency.toUpperCase();
  if (ZERO_DECIMAL.has(currency.toLowerCase())) return `${minor} ${code}`;
  return `${(minor / 100).toFixed(2)} ${code}`;
}

export function countHealth(projects: ProjectHealth[]): Record<string, number> {
  const counts: Record<string, number> = { good: 0, watch: 0, attention: 0 };
  for (const p of projects) counts[p.health] = (counts[p.health] ?? 0) + 1;
  return counts;
}

function time(value: string | null): number {
  const t = value ? Date.parse(value) : NaN;
  return Number.isNaN(t) ? -Infinity : t;
}

export function ago(value: string | null, now: number = Date.now()): string {
  const t = time(value);
  if (t === -Infinity) return 'never';
  const minutes = Math.max(0, Math.floor((now - t) / 60_000));
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} h ago`;
  return `${Math.floor(hours / 24)} d ago`;
}

// ── Oracle's weekly review (StoredReview in src/weekly_review.py) ──

// A sentence of the model's has the facts it is from; one that code wrote has none
export type ReviewSentence = { text: string; facts: string[] };

export type WeeklyReview = {
  id: string;
  written_at: string;
  since: string;
  until: string;
  headline: ReviewSentence;
  points: ReviewSentence[]; // only ever the model's own
  plan: ReviewSentence[];
  numbers: { label: string; now: number; before: number | null; unit: 'count' | 'usd' }[];
  parts: { title: string; state: 'done' | 'open' | 'info'; lines: string[]; total: number }[];
  model: string | null; // null: plain facts, no model's words
  note: string | null; // why there are no model's words
  unread: string[];
};

// How many weeks the page offers
export const REVIEWS_SHOWN = 12;

// "Dec 28 – Jan 4", in the viewer's time zone (or timeZone)
export function reviewSpan(review: Pick<WeeklyReview, 'since' | 'until'>, timeZone?: string): string {
  const day = (value: string) =>
    new Date(value).toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone });
  return `${day(review.since)} – ${day(review.until)}`;
}

// 7, or more after a Monday without a review
export function reviewDays(review: Pick<WeeklyReview, 'since' | 'until'>): number {
  return Math.round((Date.parse(review.until) - Date.parse(review.since)) / 86_400_000);
}

export function numberText(value: number, unit: string): string {
  return unit === 'usd' ? `$${value.toFixed(2)}` : String(value);
}

// Whose words the review is in, so nobody takes a model's sentence for a fact
export function reviewSource(review: Pick<WeeklyReview, 'model' | 'note' | 'written_at'>, now?: number): string {
  const written = `Written ${ago(review.written_at, now)}`;
  return review.model
    ? `${written} by the local model (${review.model}), which can be wrong: under each of its sentences is what it is from. A sentence with nothing under it is a plain fact.`
    : `${written}, in plain facts only.${review.note ? ` ${review.note}.` : ''}`;
}

// Only http(s) links are followed from the page
export function safeLink(url: string | null): string | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    return parsed.protocol === 'https:' || parsed.protocol === 'http:' ? url : null;
  } catch {
    return null;
  }
}
