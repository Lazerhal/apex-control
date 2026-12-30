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
  hidden_at: string | null; // when it was taken out of the lists and counts; null: shown
};

// The same statuses as src/forge_rules.py, in the order a request moves through them
export const STATUS_ORDER = [
  'queued', 'planning', 'building', 'review', 'approved',
  'merged', 'rejected', 'failed', 'cancelled',
];

// The page's tabs: a PR waiting for review, an approved one waiting to be merged, what still
// needs the worker, and what is over. Together they hold CR_STATUSES, and finished holds
// FINISHED, both in src/forge_rules.py (checked in tests/forge.test.mjs).
export type StatusGroup = 'review' | 'merge' | 'active' | 'finished';
export const GROUP_STATUSES: Record<StatusGroup, string[]> = {
  review: ['review'],
  merge: ['approved'],
  active: ['queued', 'planning', 'building'],
  finished: ['merged', 'rejected', 'failed', 'cancelled'],
};

// In the order the page shows them, which is also the list's order
export const GROUP_ORDER: StatusGroup[] = ['review', 'merge', 'active', 'finished'];

export const GROUP_LABELS: Record<StatusGroup, string> = {
  review: 'waiting for review',
  merge: 'approved, to merge',
  active: 'queued or building',
  finished: 'finished',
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

// A status this page does not know yet counts as active, so it is never hidden as finished
export function statusGroup(status: string): StatusGroup {
  for (const group of ['finished', 'review', 'merge'] as const) {
    if (GROUP_STATUSES[group].includes(status)) return group;
  }
  return 'active';
}

// Every known unfinished status may move to cancelled (TRANSITIONS in src/forge_rules.py).
// An unknown status offers no Cancel: the API would decide, and the page cannot say what it means
export function canCancel(cr: Pick<ChangeRequest, 'status'>): boolean {
  return (['review', 'merge', 'active'] as const).some(g => GROUP_STATUSES[g].includes(cr.status));
}

// Only a request that is over may be hidden: one still under way always shows
export function canHide(cr: Pick<ChangeRequest, 'status' | 'hidden_at'>): boolean {
  return !cr.hidden_at && statusGroup(cr.status) === 'finished';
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
  const groupRank = (s: string) => GROUP_ORDER.indexOf(statusGroup(s));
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
  review: number;
  merge: number;
  active: number;
  finished: number;
  failed: number;
};

// Hidden requests are never counted, also while the page shows them
export function countRequests(requests: Pick<ChangeRequest, 'status' | 'hidden_at'>[]): RequestCounts {
  const visible = requests.filter(cr => !cr.hidden_at);
  const counts: RequestCounts = { total: visible.length, review: 0, merge: 0, active: 0, finished: 0, failed: 0 };
  for (const cr of visible) {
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
export function requestQuery(params: { limit?: number; includeHidden?: boolean }): string {
  const q = new URLSearchParams();
  if (params.includeHidden) q.set('include_hidden', 'true');
  if (params.limit) q.set('limit', String(params.limit));
  const s = q.toString();
  return s ? `?${s}` : '';
}

// The path to cancel a request. It uses the id (a UUID), never the key, so no text from the
// list can change which path is called
export function cancelPath(cr: Pick<ChangeRequest, 'id' | 'status'>): string {
  return `/api/change-requests/${encodeURIComponent(cr.id)}/cancel${cancelQuery(cr.status)}`;
}

// The query string for POST /api/change-requests/{id}/cancel: the API cancels only if the
// status is still the one the page showed, so a request that moved on meanwhile is left alone
export function cancelQuery(status: string): string {
  return `?${new URLSearchParams({ only_from: status }).toString()}`;
}

// What to tell the person when a cancel fails, from the API's status code
export function cancelError(key: string, status: number | null): string {
  if (status === 409) return `${key} changed before it could be cancelled. Check the list and try again.`;
  if (status === 404) return `${key} no longer exists.`;
  return `Could not cancel ${key}.`;
}

// The path to hide a request, or to show it again. By id, like cancelPath
export function hidePath(cr: Pick<ChangeRequest, 'id'>, hide: boolean): string {
  return `/api/change-requests/${encodeURIComponent(cr.id)}/${hide ? 'hide' : 'unhide'}`;
}

export function hideError(key: string, hide: boolean, status: number | null): string {
  if (status === 409) return `${key} is under way again, so it stays on the list.`;
  if (status === 404) return `${key} no longer exists.`;
  return `Could not ${hide ? 'hide' : 'unhide'} ${key}.`;
}
