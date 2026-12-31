// The Decisions page's data and the pure helpers it uses (tested in tests/decisions.test.mjs).
// The decision journal (src/scribe/decisions.py): what was decided on each project and why. A
// decision that changes is not edited: a new one takes its place and the old one stays, replaced.

export type DecisionProject = { id: string; apex_id: string; key: string | null; name: string };

export type Decision = {
  id: string;
  ref: string | null; // D-012, numbered per project
  project: DecisionProject;
  date: string; // YYYY-MM-DD
  title: string;
  decision_made: string;
  rationale: string;
  context: string | null;
  options_considered: string[];
  revisit_trigger: string | null;
  made_by: string | null;
  replaced_by: string | null; // null: it stands
  replaces: string[];
};

export type DecisionData = { total: number; decisions: Decision[] };

// Every decision, a page at a time, so that the filters and the search on the page miss none. One
// that comes twice is kept once. When one was logged or deleted between two pages it starts over: the
// rest has moved, so the pages together would leave one out
export async function allDecisions(fetchPage: (path: string) => Promise<DecisionData>): Promise<Decision[]> {
  const found = new Map<string, Decision>();
  for (let offset = 0, total = 0; ;) {
    const page = await fetchPage(offset ? `/api/decisions?offset=${offset}` : '/api/decisions');
    if (offset && page.total !== total) {
      found.clear();
      offset = 0;
      continue;
    }
    total = page.total;
    for (const d of page.decisions) found.set(d.id, d);
    offset += page.decisions.length;
    if (page.decisions.length === 0 || offset >= page.total) return Array.from(found.values());
  }
}

// The list with one that was just saved, as the API gave it back: it shows even when the list can't be
// loaded again after it, so nobody logs it a second time
export function withSaved(decisions: Decision[], saved: Decision): Decision[] {
  const others = decisions.map(d => (
    d.project.id === saved.project.id && d.ref && saved.replaces.includes(d.ref) ? { ...d, replaced_by: saved.ref } : d));
  const list = others.some(d => d.id === saved.id)
    ? others.map(d => (d.id === saved.id ? saved : d))
    : [saved, ...others];
  return list.sort((a, b) => b.date.localeCompare(a.date)); // within a day the order stays
}

// The list without one that was just deleted. What it had replaced is replaced by what replaced it, or
// stands again, as in the journal
export function withoutDeleted(decisions: Decision[], gone: Decision): Decision[] {
  return decisions.filter(d => d.id !== gone.id).map(d => {
    if (d.project.id !== gone.project.id || !gone.ref) return d;
    if (d.replaced_by === gone.ref) return { ...d, replaced_by: gone.replaced_by };
    if (!d.replaces.includes(gone.ref)) return d;
    return { ...d, replaces: [...d.replaces.filter(ref => ref !== gone.ref), ...gone.replaces].sort() };
  });
}

export function projectLabel(project: { key: string | null; apex_id: string }): string {
  return project.key || project.apex_id;
}

export type DecisionFilter = {
  project?: string; // a project's id, or 'all'
  search?: string;
  replaced?: boolean; // also those a later one replaced
};

export function filterDecisions(decisions: Decision[], filter: DecisionFilter): Decision[] {
  const words = (filter.search ?? '').toLowerCase().split(/\s+/).filter(Boolean);
  return decisions.filter(d => {
    if (filter.project && filter.project !== 'all' && d.project.id !== filter.project) return false;
    if (!filter.replaced && d.replaced_by) return false;
    const text = [d.ref, d.title, d.decision_made, d.rationale, d.context, d.revisit_trigger, ...d.options_considered]
      .filter(Boolean).join(' ').toLowerCase();
    return words.every(w => text.includes(w));
  });
}

// The projects that have decisions, by their label
export function projectsOf(decisions: Decision[]): DecisionProject[] {
  const found = new Map(decisions.map(d => [d.project.id, d.project]));
  return Array.from(found.values()).sort((a, b) => projectLabel(a).localeCompare(projectLabel(b)));
}

// The title only when it says something the decision itself doesn't start with
export function hasOwnTitle(d: Pick<Decision, 'title' | 'decision_made'>): boolean {
  return !d.decision_made.split(/\s+/).join(' ').trim().startsWith(d.title.replace(/…$/, ''));
}

// A date without a time is that day everywhere: never shifted by the browser's time zone
export function dayLabel(day: string): string {
  const [year, month, date] = day.split('-').map(Number);
  if (!year || !month || !date) return day;
  return new Date(Date.UTC(year, month - 1, date)).toLocaleDateString('en-US', {
    timeZone: 'UTC', year: 'numeric', month: 'short', day: 'numeric',
  });
}

// The form's text, as typed
export type DecisionForm = {
  project_id: string;
  decision_made: string;
  rationale: string;
  title: string;
  context: string;
  options_considered: string; // one on each line
  revisit_trigger: string;
  made_by: string;
  date: string; // '' or YYYY-MM-DD
};

const BLANK: DecisionForm = {
  project_id: '', decision_made: '', rationale: '', title: '', context: '', options_considered: '',
  revisit_trigger: '', made_by: '', date: '',
};

export function emptyForm(projectId = ''): DecisionForm {
  return { ...BLANK, project_id: projectId };
}

export function formOf(d: Decision): DecisionForm {
  return {
    project_id: d.project.id,
    decision_made: d.decision_made,
    rationale: d.rationale,
    title: d.title,
    context: d.context ?? '',
    options_considered: d.options_considered.map(o => o.split(/\s*\n\s*/).join(' ')).join('\n'),
    revisit_trigger: d.revisit_trigger ?? '',
    made_by: d.made_by ?? '',
    date: d.date,
  };
}

type Body = Record<string, string | string[] | null>;

function valueOf(form: DecisionForm, field: keyof DecisionForm): string | string[] | null {
  if (field === 'options_considered') {
    return form.options_considered.split('\n').map(o => o.trim()).filter(Boolean);
  }
  return form[field].trim() || null;
}

// The request body for a new decision, or the first problem with it. The API checks more
export function bodyOf(form: DecisionForm, insteadOf: string | null = null): { body: Body } | { error: string } {
  if (!form.project_id) return { error: 'Pick a project.' };
  if (!form.decision_made.trim()) return { error: 'Say what was decided.' };
  if (!form.rationale.trim()) return { error: 'Say why: without the reason it would only be opened again.' };
  const body: Body = {};
  for (const field of Object.keys(BLANK) as (keyof DecisionForm)[]) body[field] = valueOf(form, field);
  return { body: { ...body, instead_of: insteadOf } };
}

// Only the fields an edit changed, as typed: the rest stays as stored
export function patchOf(initial: DecisionForm, form: DecisionForm): { body: Body } | { error: string } {
  if (!form.decision_made.trim()) return { error: 'Say what was decided.' };
  if (!form.rationale.trim()) return { error: 'Say why: without the reason it would only be opened again.' };
  if (!form.date) return { error: 'Give it a date.' };
  const body: Body = {};
  for (const field of Object.keys(BLANK) as (keyof DecisionForm)[]) {
    if (field !== 'project_id' && form[field] !== initial[field]) body[field] = valueOf(form, field);
  }
  return { body };
}

export function decisionPath(id?: string): string {
  return id ? `/api/decisions/${encodeURIComponent(id)}` : '/api/decisions';
}

export function saveError(status: number | null, detail: string | null): string {
  if (detail && (status === 404 || status === 409 || status === 422)) return detail;
  // No answer from the API itself (a dropped connection, a proxy's 502 or 504): it may have done it
  if (status === null || status > 500) return 'No answer came, so it may be saved: look in the list before you save it again.';
  return 'Could not save the decision.';
}
