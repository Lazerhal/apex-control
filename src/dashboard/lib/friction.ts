// The Findings page's Friction log section: its data and the pure helpers it uses (tested in
// tests/friction.test.mjs). The log itself is worked out by the API (src/friction.py).

export type FrictionProject = { id: string; apex_id: string; key: string | null; name: string };

// One item as GET /api/friction returns it (FrictionItem in src/api/friction_schemas.py)
export type FrictionItem = {
  ref: string;
  source: string;
  kind: string;
  severity: string;
  title: string;
  detail: string | null;
  project: FrictionProject | null;
  times: number | null; // null for a finding or a known issue: those are open or closed, not counted
  days: number | null;
  first_at: string | null;
  last_at: string | null;
  status: string;
  came_back: boolean;
  said: { at: string; text: string }[];
  close_in: string | null; // findings or docs: where it is closed; null: marked here
};

export type FrictionLog = { days: number; items: FrictionItem[]; more: number };

// The same lists as in src/friction.py (checked in the tests)
export const KINDS = ['pain', 'bug', 'annoyance', 'adoption'];
export const STATUSES = ['open', 'fixed', 'ignored'];
export const KIND_LABELS: Record<string, string> = {
  pain: 'hurts users',
  bug: 'bug',
  annoyance: 'annoys me',
  adoption: 'keeps people from using it',
};
// MAX_SAID in src/api/friction_schemas.py, counted in characters as Python counts them
export const TEXT_MAX = 1000;
// Items shown before "Show all"
export const FIRST_SHOWN = 8;

export function kindLabel(kind: string): string {
  return KIND_LABELS[kind] ?? kind;
}

// APEX's own errors belong to no project when none has its key
export function frictionProject(item: Pick<FrictionItem, 'project'>): string {
  return item.project ? item.project.key || item.project.apex_id : 'APEX';
}

// Without the findings: those are listed on the same page already, right above
// label: the page's project filter, all or a project's key, or its APEX id when it has no key
export function frictionPath(params: { includeClosed?: boolean; includeParked?: boolean; label: string }): string {
  const q = new URLSearchParams({ include_findings: 'false' });
  if (params.includeClosed) q.set('include_closed', 'true');
  if (params.includeParked) q.set('include_parked', 'true');
  if (params.label !== 'all') q.set('project', params.label);
  return `/api/friction?${q.toString()}`;
}

// How often it came up, or what it is when APEX does not count it
export function frictionCount(item: Pick<FrictionItem, 'source' | 'times' | 'days'>): string {
  if (item.times === null) return item.source === 'issue' ? 'known issue' : 'open';
  const times = item.times === 1 ? 'once' : `${item.times} times`;
  const often = (item.days ?? 1) > 1 ? `${times} on ${item.days} days` : times;
  return item.source === 'report' ? `you said it ${often}` : often;
}

// The buttons on an item. None on one that is closed somewhere else (closeHint says where)
export function frictionActions(item: Pick<FrictionItem, 'status' | 'close_in'>): { status: string; label: string }[] {
  if (item.close_in) return [];
  if (item.status === 'open') {
    return [{ status: 'fixed', label: 'Fixed' }, { status: 'ignored', label: 'Ignore' }];
  }
  return [{ status: 'open', label: 'Open again' }];
}

export function closeHint(item: Pick<FrictionItem, 'close_in'>): string | null {
  if (item.close_in === 'findings') return 'Mark it done in the findings above.';
  if (item.close_in === 'docs') return 'Change its fix_status in the project’s docs/known-issues.md.';
  return null;
}

// What is wrong with the form, or null when it can be sent
export function frictionFormError(form: { project: string; text: string }): string | null {
  if (!form.project) return 'Pick the project it is about.';
  const text = form.text.trim();
  if (!text) return 'Say what got in the way.';
  if (Array.from(text).length > TEXT_MAX) return `Keep it to ${TEXT_MAX} characters.`;
  return null;
}

export function frictionPayload(form: { project: string; text: string; kind: string }) {
  return { project: form.project, text: form.text.trim(), kind: form.kind, source: 'dashboard' };
}

// What the page says once it is logged: a report in familiar words counts for an older one
export function loggedMessage(answer: { counted: boolean; item: Pick<FrictionItem, 'title' | 'times'> }): string {
  if (!answer.counted) return `Logged: ${answer.item.title}`;
  const times = answer.item.times === 1 ? '1 time' : `${answer.item.times} times`;
  return `Counted for "${answer.item.title}", ${times} now.`;
}

// Undoes a wrong guess for that very report: another may be counted for the same item by then.
// Null for a new item, which has nothing to undo
export function splitPath(answer: { counted: boolean; note_id: string; item: Pick<FrictionItem, 'ref'> }): string | null {
  return answer.counted ? `/api/friction/${answer.item.ref}/split?note=${answer.note_id}` : null;
}

// The undo is offered again when it failed, unless the API says that there is nothing to undo any more
export function splitAgain(undo: string, status: number | null): string | null {
  return status === 404 || status === 409 ? null : undo;
}

// The message for a call that failed, from the API's status code (null: no answer) and its own words
export function frictionError(what: string, status: number | null, detail: string | null): string {
  if (detail && (status === 404 || status === 409)) return detail;
  if (status === 422) return `The API refused it. Check the text and try again.`;
  if (status === 429) return 'Too many at once. Wait a minute and try again.';
  // It may have been stored all the same, and a report sent twice counts twice
  if (status === null || status >= 500) return `Could not ${what}, or its answer got lost. Check the list before you try again.`;
  return `Could not ${what}. Try again.`;
}
