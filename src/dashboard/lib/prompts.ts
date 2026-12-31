// The prompt archive on the Reuse page, and the pure helpers it uses (tested in
// tests/prompts.test.mjs). Scribe archives merged Forge requests by itself; Scout answers are kept
// from the Scout page, and other prompts are typed in here.

export type PromptProject = { id: string; apex_id: string; key: string | null; name: string };

export type PromptItem = {
  id: string;
  source: 'forge' | 'scout' | 'manual';
  source_ref: string | null;
  kind: string;
  title: string;
  prompt_preview: string;
  result_preview: string | null;
  link: string | null;
  project: PromptProject | null;
  model: string | null;
  provider: string | null;
  on_a_plan: boolean;
  fallback_reason: string | null;
  tries: number | null;
  pr_commits: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  cost_usd: number | null;
  duration_ms: number | null;
  rating: number | null;
  note: string | null;
  tags: string[];
  used_count: number;
  last_used_at: string | null;
  redacted: boolean;
  result_pending: boolean;
  worked_at: string;
};

export type PromptDetail = PromptItem & { prompt: string; result: string | null };

export type ModelRouting = {
  kind: string;
  model: string;
  kept: number;
  builds: number;
  first_time: number;
  rating: number | null;
  cost_usd: number | null;
  on_a_plan: boolean;
};

export type PromptList = { items: PromptItem[]; total: number; routing: ModelRouting[] };

// The list with the entry that was just saved on top when it isn't in there: the search may not
// match it, or the list could not be loaded again
export function withSaved(items: PromptItem[], saved: PromptItem | null): PromptItem[] {
  return !saved || items.some(item => item.id === saved.id) ? items : [saved, ...items];
}

// The list after one entry was changed, or with null deleted, until it is loaded again
export function withChange(list: PromptList, id: string, entry: PromptItem | null): PromptList {
  if (!list.items.some(item => item.id === id)) return list;
  if (entry) return { ...list, items: list.items.map(item => (item.id === id ? entry : item)) };
  return { ...list, items: list.items.filter(item => item.id !== id), total: list.total - 1 };
}

// An entry after its prompt was copied. Only the count is taken over, so an answer that comes late
// never undoes an edit
export function withUse<T extends PromptItem>(item: T, used: PromptItem): T {
  if (item.id !== used.id || item.used_count >= used.used_count) return item;
  return { ...item, used_count: used.used_count, last_used_at: used.last_used_at };
}

// The same kinds as KINDS in src/scribe/prompt_rules.py (checked in the tests)
export const KINDS = ['build', 'research', 'review', 'writing', 'planning', 'other'];
export const PAGE = 20;
export const MAX_LIMIT = 200; // the API's own
export const MAX_TAGS = 20;
export const MAX_TAG = 40;

export function promptsPath(filter: { search?: string; kind?: string; best?: boolean; limit?: number }): string {
  const q = new URLSearchParams();
  // The API's own limit on a search
  const search = (filter.search ?? '').trim().slice(0, 200);
  if (search) q.set('q', search);
  if (filter.kind && filter.kind !== 'all') q.set('kind', filter.kind);
  if (filter.best) q.set('best', 'true');
  q.set('limit', String(Math.min(filter.limit ?? PAGE, MAX_LIMIT)));
  return `/api/prompts?${q}`;
}

export function promptPath(id: string, action = ''): string {
  return `/api/prompts/${encodeURIComponent(id)}${action && `/${action}`}`;
}

export function keepReportPath(reportId: string): string {
  return `/api/prompts/scout/${encodeURIComponent(reportId)}`;
}

export function money(usd: number): string {
  return usd > 0 && usd < 0.01 ? 'under $0.01' : `$${usd.toFixed(2)}`;
}

// What it cost, in words: a run on a subscription was not paid for by itself
export function costText(cost: number | null, onAPlan: boolean): string | null {
  if (cost === null) return null;
  if (cost === 0) return 'free';
  return onAPlan ? `worth ${money(cost)}, on a plan` : money(cost);
}

function count(n: number, word: string): string {
  return `${n} ${word}${n === 1 ? '' : 's'}`;
}

// How a Forge build went, null for anything else
export function buildText(item: Pick<PromptItem, 'tries' | 'pr_commits'>): string | null {
  const parts: string[] = [];
  if (item.tries !== null) parts.push(item.tries === 1 ? 'built at the first try' : `took ${item.tries} tries`);
  if (item.pr_commits !== null) {
    parts.push(item.pr_commits === 1 ? 'merged as built' : `${item.pr_commits} commits before the merge`);
  }
  return parts.length ? parts.join(', ') : null;
}

export function sourceText(item: Pick<PromptItem, 'source' | 'source_ref'>): string {
  if (item.source === 'forge') return `Forge ${item.source_ref ?? ''}`.trim();
  return item.source === 'scout' ? 'Scout' : 'added by hand';
}

// One line of the "what worked, by model" list
export function routingText(row: ModelRouting): string {
  const parts = [`${row.kept} kept`];
  if (row.builds) parts.push(`${row.first_time} of ${count(row.builds, 'build')} merged untouched at the first try`);
  if (row.rating !== null) parts.push(`rated ${row.rating.toFixed(1)} on average`);
  const cost = costText(row.cost_usd, row.on_a_plan);
  if (cost) parts.push(`${cost}, median`);
  return parts.join(' · ');
}

// The form's text, as typed
export type PromptForm = {
  title: string;
  kind: string;
  prompt: string;
  result: string;
  project: string;
  model: string;
  link: string;
  tags: string;
  rating: string;
  note: string;
};

export function emptyForm(): PromptForm {
  return { title: '', kind: 'other', prompt: '', result: '', project: '', model: '', link: '', tags: '', rating: '', note: '' };
}

export function formOf(entry: PromptDetail): PromptForm {
  return {
    title: entry.title, kind: entry.kind, prompt: entry.prompt, result: entry.result ?? '',
    project: entry.project?.key ?? '', model: entry.model ?? '', link: entry.link ?? '',
    tags: entry.tags.join(', '), rating: entry.rating === null ? '' : String(entry.rating),
    note: entry.note ?? '',
  };
}

export type PromptBody = {
  title: string | null;
  kind: string;
  prompt: string;
  result: string | null;
  project: string | null;
  model: string | null;
  link: string | null;
  tags: string[];
  rating: number | null;
  note: string | null;
};

// As typed: the API looks for keys in them before it makes them small letters
export function splitTags(text: string): string[] {
  return Array.from(new Set(text.split(',').map(t => t.trim()).filter(Boolean)));
}

function clean(form: PromptForm): PromptBody {
  const text = (value: string) => value.trim() || null;
  return {
    title: text(form.title), kind: form.kind, prompt: form.prompt.trim(), result: text(form.result),
    project: text(form.project)?.toUpperCase() ?? null, model: text(form.model), link: text(form.link),
    tags: splitTags(form.tags), rating: form.rating ? Number(form.rating) : null, note: text(form.note),
  };
}

// The first plain mistake in what is about to be sent, or null. The API checks the same and more
function problem(body: Partial<PromptBody>, isNew: boolean): string | null {
  if ('prompt' in body && !body.prompt) return 'Paste the prompt.';
  if (!isNew && 'title' in body && !body.title) return 'Give it a title.';
  if (body.project && !/^[A-Z]{2,5}$/.test(body.project)) return `Not a project key: ${body.project}`;
  if (body.link && !/^https?:\/\/\S+$/i.test(body.link)) return 'The link must start with https:// or http://';
  if (body.tags && body.tags.length > MAX_TAGS) return `At most ${MAX_TAGS} tags.`;
  if (body.tags?.some(t => t.length > MAX_TAG)) return `Keep each tag to ${MAX_TAG} characters.`;
  return null;
}

// What to send for a new entry, or with `before`, only what an edit changed
export function bodyOf(form: PromptForm, before?: PromptForm): { body: Partial<PromptBody> } | { error: string } {
  const body: Partial<PromptBody> = clean(form);
  if (before) {
    const old = clean(before);
    for (const key of Object.keys(old) as (keyof PromptBody)[]) {
      if (JSON.stringify(old[key]) === JSON.stringify(body[key])) delete body[key];
    }
  }
  const error = problem(body, !before);
  return error ? { error } : { body };
}

export function promptError(what: string, status: number | null, detail: string | null, gone = 'That entry is no longer there.'): string {
  if (status === 404) return gone;
  if (status === 422 && detail) return detail;
  return `Could not ${what}.`;
}

// Whether saving took something out of what was sent, by the [redacted] in what came back
export function wasRedacted(sent: Partial<PromptBody>, saved: PromptDetail): boolean {
  const marks = (value: unknown) => JSON.stringify(value ?? '').split('[redacted]').length - 1;
  return (Object.keys(sent) as (keyof PromptBody)[]).some(
    key => key !== 'project' && marks(saved[key]) > marks(sent[key]));
}

export const REDACTED_NOTE ='Something in it looked like a key or password, so it was replaced with [redacted].';
