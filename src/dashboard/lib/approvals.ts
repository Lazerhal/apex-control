// The Approvals page's data and the pure helpers it uses (tested in tests/approvals.test.mjs).

export type Approval = {
  id: string;
  number: number;
  key: string;
  project_id: string | null;
  project_key: string | null;
  type: string;
  level: string;
  title: string;
  description: string;
  proposed_action: Record<string, unknown>;
  undo: string | null;
  outcome: string | null;
  outcome_at: string | null;
  apex_may_act: boolean;
  requested_by: string;
  status: string;
  expires_at: string | null;
  telegram_message_id: string | null;
  decided_by: string | null;
  responded_at: string | null;
  response_note: string | null;
  confirm_expires_at: string | null;
  created_at: string;
  updated_at: string;
};

// The answer to an approve: an L3 request also brings the code to confirm it with
export type ApproveAnswer = Approval & { confirm_code?: string | null };

// An action type's level now (GET /api/approvals/levels)
export type ActionLevel = {
  type: string;
  level: string;
  level_name: string;
  table_level: string;
  fixed: boolean;
  clean_runs: number;
  promote_after: number;
  changed_by: string | null;
  changed_at: string | null;
  reason: string | null;
};

export type ControlState = {
  paused: boolean;
  reason: string | null;
  changed_by: string | null;
  changed_at: string | null;
};

// The same statuses as src/approval_rules.py (checked in tests/approvals.test.mjs)
export const STATUSES = ['pending', 'awaiting_confirm', 'approved', 'rejected', 'expired', 'cancelled'];
// The same levels as LEVELS and LEVEL_NAMES in src/approval_rules.py (checked in the tests)
export const LEVELS = ['L1', 'L2', 'L3', 'L4'];
export const LEVEL_NAMES: Record<string, string> = {
  L1: 'Suggest',
  L2: 'Draft, then approve',
  L3: 'Confirm, then execute',
  L4: 'Automatic',
};
// How long a confirm code works: CONFIRM_SECONDS in src/approval_rules.py
export const CONFIRM_SECONDS = 60;

// The page's tabs. waiting holds OPEN in src/approval_rules.py
export type Group = 'waiting' | 'approved' | 'rejected' | 'ended';
export const GROUP_STATUSES: Record<Group, string[]> = {
  waiting: ['pending', 'awaiting_confirm'],
  approved: ['approved'],
  rejected: ['rejected'],
  ended: ['expired', 'cancelled'],
};
export const GROUP_ORDER: Group[] = ['waiting', 'approved', 'rejected', 'ended'];
export const GROUP_LABELS: Record<Group, string> = {
  waiting: 'waiting for you',
  approved: 'approved',
  rejected: 'rejected',
  ended: 'expired or cancelled',
};

export const STATUS_COLORS: Record<string, string> = {
  pending: '#F59E0B',
  awaiting_confirm: '#EF4444',
  approved: '#10B981',
  rejected: '#6B7280',
  expired: '#4B5563',
  cancelled: '#4B5563',
};

export const LEVEL_COLORS: Record<string, string> = {
  L1: '#60A5FA',
  L2: '#F59E0B',
  L3: '#EF4444',
  L4: '#10B981',
};

// A level with its name, e.g. "L3 Confirm, then execute"; an unknown level as it is
export function levelLabel(level: string): string {
  return LEVEL_NAMES[level] ? `${level} ${LEVEL_NAMES[level]}` : level;
}

// What the Approve button says: an L1 is only marked as seen, an L3 asks for its code next
export function approveLabel(level: string): string {
  if (level === 'L1') return 'Mark as seen';
  if (level === 'L3') return 'Approve (then confirm)';
  return 'Approve';
}

// A status this page does not know yet counts as waiting, so it is never hidden as done
export function statusGroup(status: string): Group {
  for (const group of ['approved', 'rejected', 'ended'] as const) {
    if (GROUP_STATUSES[group].includes(status)) return group;
  }
  return 'waiting';
}

// Only the known waiting statuses offer Approve and Reject: for anything else the API decides
export function canDecide(req: Pick<Approval, 'status'>): boolean {
  return GROUP_STATUSES.waiting.includes(req.status);
}

// Waiting requests first, the longest wait first; then the rest, newest first
export function sortApprovals<T extends Pick<Approval, 'status' | 'number'>>(requests: T[]): T[] {
  return [...requests].sort((a, b) => {
    const aw = statusGroup(a.status) === 'waiting', bw = statusGroup(b.status) === 'waiting';
    if (aw !== bw) return aw ? -1 : 1;
    return aw ? a.number - b.number : b.number - a.number;
  });
}

export type ApprovalFilter = {
  group?: Group | 'all';
  search?: string; // words to find in the key, title, type, requester or project
};

export function filterApprovals(requests: Approval[], filter: ApprovalFilter): Approval[] {
  const words = (filter.search ?? '').toLowerCase().split(/\s+/).filter(Boolean);
  return requests.filter(req => {
    if (filter.group && filter.group !== 'all' && statusGroup(req.status) !== filter.group) return false;
    if (words.length) {
      const text = [req.key, req.title, req.type, req.requested_by, req.project_key ?? '']
        .join(' ').toLowerCase();
      if (!words.every(w => text.includes(w))) return false;
    }
    return true;
  });
}

export type ApprovalCounts = Record<Group, number> & { total: number; confirmWaiting: number; automatic: number };

export function countApprovals(requests: Pick<Approval, 'status' | 'level' | 'decided_by'>[]): ApprovalCounts {
  const counts: ApprovalCounts = { total: requests.length, waiting: 0, approved: 0, rejected: 0, ended: 0, confirmWaiting: 0, automatic: 0 };
  for (const req of requests) {
    const group = statusGroup(req.status);
    counts[group] += 1;
    if (group === 'waiting' && req.level === 'L3') counts.confirmWaiting += 1;
    if (req.decided_by === 'auto') counts.automatic += 1;
  }
  return counts;
}

// Whole seconds left until a time (0 once it has passed, or for no time)
export function secondsLeft(iso: string | null | undefined, now: number = Date.now()): number {
  if (!iso) return 0;
  const left = Math.ceil((Date.parse(iso) - now) / 1000);
  return Number.isFinite(left) && left > 0 ? left : 0;
}

// The path for a decision. It uses the id (a UUID), never the key, so no text from the list
// can change which path is called
export type Step = 'approve' | 'reject' | 'confirm';
export function decisionPath(req: Pick<Approval, 'id'>, step: Step): string {
  return `/api/approvals/${encodeURIComponent(req.id)}/${step}`;
}

// What an approve sends along. A Ventures draft's words can change while it waits, so the API gets
// the version that was on the screen and refuses another
export function approveBody(req: Pick<Approval, 'proposed_action'>): { draft_version: number } | undefined {
  const draft = req.proposed_action?.draft as { version?: unknown } | null | undefined;
  return typeof draft?.version === 'number' ? { draft_version: draft.version } : undefined;
}

// What to tell the person when a decision fails, from the API's status code and detail
export function decisionError(key: string, step: Step, status: number | null, detail?: string | null): string {
  if (status === 403) return `Only the owner may ${step} ${key}.`;
  if (status === 404) return `${key} no longer exists.`;
  if (status === 409 && detail) return detail;
  if (status === 409) return `${key} changed before it could be ${step === 'confirm' ? 'confirmed' : `${step}d`}. Check the list.`;
  return `Could not ${step} ${key}.`;
}

// The proposed action as readable text; an empty one says so
export function actionText(action: Record<string, unknown> | null | undefined, max = 4000): string {
  if (!action || Object.keys(action).length === 0) return '(nothing more than the description)';
  const text = JSON.stringify(action, null, 2);
  return text.length > max ? `${text.slice(0, max - 1)}…` : text;
}

// Who decided, in words
export function decidedBy(value: string | null): string {
  if (!value) return '';
  if (value === 'auto') return 'automatically (L4)';
  if (value === 'timeout') return 'nobody, it expired';
  if (value === 'telegram') return 'you, in Telegram';
  if (value.startsWith('dashboard:')) return 'you, on the dashboard';
  return value;
}

// The request's description as one short line for the list; the whole of it shows when opened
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
