// The Ventures page's data and the pure helpers it uses (tested in tests/ventures.test.mjs).
// GET /api/ventures gives it (src/api/ventures_schemas.py).

export type VentureLine = { text: string; tone: 'info' | 'attention'; page: string | null };

export type VentureRequest = {
  key: string;
  type: string;
  level: string;
  title: string;
  project_key: string | null;
  created_at: string;
};

export type VentureRole = {
  id: string;
  name: string;
  title: string;
  who: string;
  about: string;
  kinds: string[];
  lines: VentureLine[];
  unread: boolean;
  requests: VentureRequest[];
};

// The same states as State in src/ventures/drafts.py (checked in tests/ventures.test.mjs)
export type DraftState = 'waiting' | 'ready' | 'posted' | 'rejected' | 'failed' | 'ended';

export type VentureDraft = {
  id: string;
  key: string;
  state: DraftState;
  status: string;
  level: string;
  role: string;
  role_name: string;
  kind: string;
  kind_name: string;
  project_key: string | null;
  private: boolean; // its words are only for the owner's login
  where: string;
  subject: string | null;
  text: string;
  why: string;
  sources: { label: string; text: string; url: string | null }[];
  after: string;
  // Where APEX put it once it was approved (a newsletter: in Listmonk), or why it isn't there yet
  handed: { words: string | null; url: string | null; problem: string | null } | null;
  version: number;
  filed_text: string | null;
  filed_subject: string | null;
  created_at: string;
  expires_at: string | null;
  responded_at: string | null;
  response_note: string | null;
};

export type Ventures = { roles: VentureRole[]; drafts: VentureDraft[] };

// The API's limits (MAX_TEXT and MAX_SUBJECT in src/ventures/drafts.py)
export const TEXT_MAX = 8_000;
export const SUBJECT_MAX = 200;

export const SECTIONS: { title: string; states: DraftState[]; empty: string }[] = [
  { title: 'Waiting for you', states: ['waiting'], empty: 'No drafts wait for you.' },
  { title: 'Ready to copy', states: ['ready'], empty: 'Nothing is approved and ready to copy.' },
  { title: 'Over, last 14 days', states: ['posted', 'rejected', 'failed', 'ended'], empty: '' },
];

export const STATE_LABELS: Record<DraftState, string> = {
  waiting: 'waits for you',
  ready: 'ready to copy',
  posted: 'posted by you',
  rejected: 'turned down',
  failed: 'went wrong',
  ended: 'expired or withdrawn',
};

export const STATE_COLORS: Record<DraftState, string> = {
  waiting: '#F59E0B',
  ready: '#10B981',
  posted: '#60A5FA',
  rejected: '#6B7280',
  failed: '#EF4444',
  ended: '#4B5563',
};

// The drafts of one role, or of all, that stand in one of these states
export function draftsIn<T extends Pick<VentureDraft, 'state' | 'role'>>(drafts: T[], states: DraftState[], role: string | null): T[] {
  return drafts.filter(d => states.includes(d.state) && (role === null || d.role === role));
}

// What a role has waiting, for its card: its drafts and the other requests that belong to it
export function waitingLine(role: VentureRole, drafts: Pick<VentureDraft, 'state' | 'role'>[]): string {
  const waiting = draftsIn(drafts, ['waiting'], role.id).length;
  const parts = [
    waiting ? `${waiting} draft${waiting === 1 ? '' : 's'}` : null,
    role.requests.length ? `${role.requests.length} approval${role.requests.length === 1 ? '' : 's'}` : null,
  ].filter(Boolean);
  return parts.length ? `${parts.join(' and ')} waiting for you` : 'Nothing waits for you';
}

// A draft's name in the list: CMO: Social post for GGD
export function draftName(draft: Pick<VentureDraft, 'role_name' | 'kind_name' | 'project_key'>): string {
  return `${draft.role_name}: ${draft.kind_name}${draft.project_key ? ` for ${draft.project_key}` : ''}`;
}

// What Copy puts on the clipboard. The subject is copied on its own, since it goes in another field
export type Copied = 'text' | 'subject';
export function copyValue(draft: Pick<VentureDraft, 'subject' | 'text'>, what: Copied): string {
  return what === 'subject' ? draft.subject ?? '' : draft.text;
}

export type Edit = { text: string; subject: string | null; base: number };

export function editOf(draft: Pick<VentureDraft, 'text' | 'subject' | 'version'>): Edit {
  return { text: draft.text, subject: draft.subject, base: draft.version };
}

// What is wrong with a draft that is being edited, or null when it can be saved. In characters as
// Python counts them
export function editError(edit: Edit): string | null {
  const length = (value: string) => Array.from(value.trim()).length;
  if (!edit.text.trim()) return 'The draft is empty.';
  if (length(edit.text) > TEXT_MAX) return `Keep the draft to ${TEXT_MAX.toLocaleString('en-US')} characters: it has ${length(edit.text).toLocaleString('en-US')}.`;
  if (edit.subject !== null && !edit.subject.trim()) return 'The subject is empty.';
  if (edit.subject !== null && length(edit.subject) > SUBJECT_MAX) return `Keep the subject to ${SUBJECT_MAX} characters.`;
  return null;
}

// What PATCH /api/ventures/drafts/{id} takes
export function editBody(edit: Edit): { text: string; base: number; subject?: string } {
  return { text: edit.text.trim(), base: edit.base, ...(edit.subject === null ? {} : { subject: edit.subject.trim() }) };
}

export type VentureStep = 'change' | 'approve' | 'reject' | 'mark as posted';

// The path and method of a step. It uses the id (a UUID), never text from the list
export function stepCall(draft: Pick<VentureDraft, 'id'>, step: VentureStep): { path: string; method: string } {
  const id = encodeURIComponent(draft.id);
  if (step === 'change') return { path: `/api/ventures/drafts/${id}`, method: 'PATCH' };
  return { path: `/api/approvals/${id}/${step === 'mark as posted' ? 'outcome' : step}`, method: 'POST' };
}

// Only Hunter marks one as posted, and not at L1, where the API keeps no outcome. A newsletter isn't there to
// send before APEX tried to put it in Listmonk, and marked earlier it would never get there
export function canMarkPosted(draft: Pick<VentureDraft, 'state' | 'level' | 'kind' | 'handed'>): boolean {
  return draft.state === 'ready' && draft.level !== 'L1' && !(draft.kind === 'newsletter' && !draft.handed);
}

// What the button says with which he tells that it went out
export function postedLabel(draft: Pick<VentureDraft, 'kind'>): string {
  return draft.kind === 'newsletter' ? 'I’ve sent it' : 'I’ve posted it';
}

// The message for a step that failed, from the API's status code (null: no answer came)
export function stepError(key: string, step: VentureStep, status: number | null, detail: string | null = null): string {
  if (status === null) return `No answer came back, so ${key} may have changed. Refresh to see before you try again.`;
  if (status === 403) return `Only you can ${step} ${key}, and this login isn’t the owner’s.`;
  if (status === 409 && detail) return detail;
  if (status === 404) return `${key} is gone. Refresh the page.`;
  if (status === 422) return 'The API refused the words. Check them for characters that can’t be saved.';
  return `Could not ${step} ${key}. Try again.`;
}
