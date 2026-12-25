// The Findings page's data and the pure helpers it uses (tested in tests/findings.test.mjs).
// Findings are Oracle's recommendations (the recommendations table). Sentinel's findings
// ingestor writes them from Sentry and Plausible (src/findings_ingest) once those are set up,
// and Oracle's daily improvement engine later, so the page must still read well when empty.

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

export type ProjectChoice = { label: string; key: string | null };

// One filter chip per live project, from the projects list, so a project shows even when
// none of its findings is loaded. Only a project with a key can be filtered by the API.
export function projectChoices(projects: { key?: string | null; apex_id: string }[]): ProjectChoice[] {
  const seen = new Map<string, ProjectChoice>();
  for (const p of projects) {
    const label = p.key || p.apex_id;
    if (!seen.has(label)) seen.set(label, { label, key: p.key || null });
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
  limit?: number;
  project?: string | null;
  severity?: string;
}): string {
  const q = new URLSearchParams();
  if (params.includeClosed) q.set('include_closed', 'true');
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
