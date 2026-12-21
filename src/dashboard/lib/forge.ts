// The Forge page's data and the pure helpers it uses (tested in tests/forge.test.mjs).

export type ChangeRequest = {
  id: string;
  key: string;
  project_id: string;
  project_key: string;
  requested_by: string;
  text: string;
  model: string;
  status: string;
  branch: string | null;
  worktree_path: string | null;
  pr_url: string | null;
  pr_number: number | null;
  turns_used: number;
  error: string | null;
  created_at: string;
  updated_at: string;
  finished_at: string | null;
};

// The same statuses as src/forge_rules.py, in the order a request moves through them
export const STATUS_ORDER = [
  'queued', 'planning', 'building', 'review', 'approved',
  'merged', 'rejected', 'failed', 'cancelled',
];

// The page's tabs: what still needs the worker, what waits for a person, and what is over
export type StatusGroup = 'active' | 'review' | 'finished';
export const GROUP_STATUSES: Record<StatusGroup, string[]> = {
  active: ['queued', 'planning', 'building'],
  review: ['review', 'approved'],
  finished: ['merged', 'rejected', 'failed', 'cancelled'],
};

export const STATUS_COLORS: Record<string, string> = {
  queued: '#6B7280',
  planning: '#8B5CF6',
  building: '#3B82F6',
  review: '#F59E0B',
  approved: '#10B981',
  merged: '#10B981',
  rejected: '#6B7280',
  failed: '#EF4444',
  cancelled: '#4B5563',
};

export function statusGroup(status: string): StatusGroup {
  if (GROUP_STATUSES.active.includes(status)) return 'active';
  if (GROUP_STATUSES.review.includes(status)) return 'review';
  return 'finished';
}

// Every unfinished status may move to cancelled (TRANSITIONS in src/forge_rules.py)
export function canCancel(cr: Pick<ChangeRequest, 'status'>): boolean {
  return statusGroup(cr.status) !== 'finished';
}

// The PR link to show, only when it is an https link to GitHub: the API takes any text here,
// and a javascript: or other address must never become a clickable link
export function safePrUrl(url: string | null | undefined): string | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== 'https:' || parsed.hostname !== 'github.com') return null;
    if (parsed.username || parsed.password) return null;
    return parsed.href;
  } catch {
    return null;
  }
}

// The PR's short label: #N when the number is known, else "PR"
export function prLabel(cr: Pick<ChangeRequest, 'pr_number'>): string {
  return cr.pr_number ? `#${cr.pr_number}` : 'PR';
}

// Requests in progress first (in the order they move), newest first within each status;
// the key settles ties so the order never jumps
export function sortRequests<T extends Pick<ChangeRequest, 'status' | 'created_at' | 'key'>>(requests: T[]): T[] {
  const rank = (s: string) => {
    const n = STATUS_ORDER.indexOf(s);
    return n === -1 ? STATUS_ORDER.length : n;
  };
  const groupRank = (s: string) => ['review', 'active', 'finished'].indexOf(statusGroup(s));
  return [...requests].sort((a, b) =>
    groupRank(a.status) - groupRank(b.status)
    || (statusGroup(a.status) === 'finished' ? 0 : rank(a.status) - rank(b.status))
    || Date.parse(b.created_at) - Date.parse(a.created_at)
    || (a.key < b.key ? -1 : a.key > b.key ? 1 : 0));
}

export type RequestFilter = {
  group?: StatusGroup | 'all';
  project?: string; // a project key, or 'all'
  search?: string; // words to find in the key, text, branch or requester
};

export function filterRequests(requests: ChangeRequest[], filter: RequestFilter): ChangeRequest[] {
  const words = (filter.search ?? '').toLowerCase().split(/\s+/).filter(Boolean);
  return requests.filter(cr => {
    if (filter.group && filter.group !== 'all' && statusGroup(cr.status) !== filter.group) return false;
    if (filter.project && filter.project !== 'all' && cr.project_key !== filter.project) return false;
    if (words.length) {
      const text = [cr.key, cr.text, cr.branch ?? '', cr.requested_by].join(' ').toLowerCase();
      if (!words.every(w => text.includes(w))) return false;
    }
    return true;
  });
}

export type RequestCounts = {
  total: number;
  active: number;
  review: number;
  finished: number;
  failed: number;
};

export function countRequests(requests: Pick<ChangeRequest, 'status'>[]): RequestCounts {
  const counts: RequestCounts = { total: requests.length, active: 0, review: 0, finished: 0, failed: 0 };
  for (const cr of requests) {
    counts[statusGroup(cr.status)] += 1;
    if (cr.status === 'failed') counts.failed += 1;
  }
  return counts;
}

// The project keys to offer as filters, in a stable order
export function projectOptions(requests: Pick<ChangeRequest, 'project_key'>[]): string[] {
  return Array.from(new Set(requests.map(cr => cr.project_key))).sort();
}

// The request's text as one short line for the list; the full text shows when opened
export function summary(text: string, max = 140): string {
  const line = text.replace(/\s+/g, ' ').trim();
  return line.length > max ? `${line.slice(0, max - 1).trimEnd()}…` : line;
}

// How long ago a time was, in the largest whole unit ("just now", "5m ago", "3h ago", "2d ago")
export function ago(iso: string, now: number = Date.now()): string {
  const seconds = Math.max(0, Math.floor((now - Date.parse(iso)) / 1000));
  if (seconds < 60) return 'just now';
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return `${hours}h ago`;
  return `${Math.floor(hours / 24)}d ago`;
}

// The query string for GET /api/change-requests
export function requestQuery(params: { limit?: number }): string {
  const q = new URLSearchParams();
  if (params.limit) q.set('limit', String(params.limit));
  const s = q.toString();
  return s ? `?${s}` : '';
}

// The query string for POST /api/change-requests/{key}/cancel: the API cancels only if the
// status is still the one the page showed, so a request that moved on meanwhile is left alone
export function cancelQuery(status: string): string {
  return `?${new URLSearchParams({ only_from: status }).toString()}`;
}

// What to tell the person when a cancel fails, from the API's status code
export function cancelError(key: string, status: number | null): string {
  if (status === 409) return `${key} changed before it could be cancelled. The list is refreshed; check it and try again.`;
  if (status === 404) return `${key} no longer exists.`;
  return `Could not cancel ${key}.`;
}
