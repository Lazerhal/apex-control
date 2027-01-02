// The Reuse page's data and the pure helpers it uses (tested in tests/reuse.test.mjs).
// The reuse registry (reusable_assets) holds code, components, prompts and the like that one
// project has and others can use. Hunter keeps it from this page; the hourly reuse-check job
// (src/reuse) seeds it with the known patterns, finds which projects have one, and checks what the
// entries point to. Suggestions are Oracle's open reuse-suggestion findings, made every day by
// src/reuse/suggest.py.
import type { Finding } from './findings';

export type ReuseProject = {
  id: string;
  apex_id: string;
  key: string | null;
  name: string;
};

// Where a project has a known pattern: the plainest places, and how many more there are
export type ReuseFound = {
  project: ReuseProject;
  places: { path: string; url: string | null }[];
  more: number;
};

// How the last look at a project went. refused: why it couldn't be looked at
export type ReuseCheck = { project: ReuseProject; checked: string | null; refused: string | null };

export type ReuseAsset = {
  id: string;
  name: string;
  type: string;
  description: string;
  source_project: ReuseProject | null;
  repo_path: string | null;
  repo_url: string | null;
  used_by: ReuseProject[];
  used_by_gone: number;
  tags: string[];
  quality_score: number | null;
  last_validated: string | null;
  path_missing: boolean; // repo_path is not on the source project's main branch
  found_in: ReuseFound[];
  created_at: string | null;
  updated_at: string | null;
};

export type ReuseData = { assets: ReuseAsset[]; checks: ReuseCheck[]; suggestions: Finding[] };

// The same kinds as REUSE_TYPES in src/api/schemas.py (checked in the tests)
export const TYPES = ['code', 'component', 'prompt', 'template', 'workflow', 'config', 'doc', 'other'];
export const MAX_TAGS = 20;
export const MAX_USED_BY = 50;

export const QUALITY_LABELS: Record<number, string> = {
  1: 'rough',
  2: 'works once',
  3: 'solid',
  4: 'used in a few projects',
  5: 'proven everywhere',
};

// How much work a suggestion is at a guess: the same words as EFFORT_WORDS in src/reuse/match.py
// (checked in the tests)
export const EFFORT_WORDS: Record<string, string> = {
  small: 'a few hours',
  medium: 'about a day',
  large: 'a few days',
};

// Why a suggestion fits: the local model's words when there are any, then the plain facts
export function reasonsOf(suggestion: Pick<Finding, 'rationale'>): string[] {
  return suggestion.rationale.split(/\n{2,}/).map(part => part.trim()).filter(Boolean);
}

// What a suggestion goes by, without the line that only the next run finds it by
export function evidenceOf(suggestion: Pick<Finding, 'supporting_signals'>): string[] {
  return Array.from(new Set(suggestion.supporting_signals ?? [])).filter(line => !line.startsWith('Source: '));
}

export function projectLabel(project: ReuseProject): string {
  return project.key || project.apex_id;
}

export type ReuseFilter = {
  type?: string; // a type, or 'all'
  project?: string; // a project key: from it, used by it or found in it; or 'all'
  search?: string;
};

function labelsOf(asset: ReuseAsset): string[] {
  const projects = [asset.source_project, ...asset.used_by, ...asset.found_in.map(f => f.project)];
  return projects.filter((p): p is ReuseProject => p !== null).map(projectLabel);
}

export function filterAssets(assets: ReuseAsset[], filter: ReuseFilter): ReuseAsset[] {
  const words = (filter.search ?? '').toLowerCase().split(/\s+/).filter(Boolean);
  return assets.filter(a => {
    if (filter.type && filter.type !== 'all' && a.type !== filter.type) return false;
    if (filter.project && filter.project !== 'all' && !labelsOf(a).includes(filter.project)) return false;
    if (words.length) {
      const places = a.found_in.flatMap(f => f.places.map(p => p.path));
      const text = [a.name, a.description, a.repo_path ?? '', ...a.tags, ...places].join(' ').toLowerCase();
      if (!words.every(w => text.includes(w))) return false;
    }
    return true;
  });
}

// The project labels found on the entries, sorted
export function projectOptions(assets: ReuseAsset[]): string[] {
  return Array.from(new Set(assets.flatMap(labelsOf))).sort();
}

// What the checks come to, in at most two lines. The date is the oldest one, so that it is true of
// every project it names
export function checkLines(checks: ReuseCheck[]): string[] {
  const looked = checks.filter(c => !c.refused && c.checked);
  const refused = checks.filter(c => c.refused);
  const lines: string[] = [];
  if (looked.length) {
    const since = looked.map(c => c.checked as string).sort()[0];
    lines.push(`Looked through on ${since}: ${looked.map(c => projectLabel(c.project)).join(', ')}`);
  }
  if (refused.length) {
    lines.push(`Not looked through: ${refused.map(c =>
      `${projectLabel(c.project)} (${c.refused}${c.checked ? `; last on ${c.checked}` : ''})`).join(', ')}`);
  }
  return lines;
}

export function countByType(assets: ReuseAsset[]): Record<string, number> {
  const counts: Record<string, number> = {};
  for (const a of assets) counts[a.type] = (counts[a.type] ?? 0) + 1;
  return counts;
}

// The form's text, as typed
export type AssetForm = {
  name: string;
  type: string;
  description: string;
  source_project: string; // a project key, or ''
  repo_path: string;
  used_by: string; // keys, separated by commas or spaces
  tags: string; // separated by commas
  quality_score: string; // '' or 1 to 5
  last_validated: string; // '' or YYYY-MM-DD
  // A source project with no key, by its APEX id: shown in source_project, kept as long as the
  // field still reads it, cleared when the field is emptied. '' when there is none
  source_fixed: string;
};

export function emptyForm(): AssetForm {
  return { name: '', type: 'code', description: '', source_project: '', repo_path: '',
    used_by: '', tags: '', quality_score: '', last_validated: '', source_fixed: '' };
}

export function formOf(asset: ReuseAsset): AssetForm {
  return {
    name: asset.name,
    type: asset.type,
    description: asset.description,
    source_project: asset.source_project ? projectLabel(asset.source_project) : '',
    source_fixed: asset.source_project && !asset.source_project.key ? asset.source_project.apex_id : '',
    repo_path: asset.repo_path ?? '',
    used_by: asset.used_by.map(p => p.key).filter(Boolean).join(', '),
    tags: asset.tags.join(', '),
    quality_score: asset.quality_score === null ? '' : String(asset.quality_score),
    last_validated: asset.last_validated ?? '',
  };
}

export function splitKeys(text: string): string[] {
  return Array.from(new Set(text.split(/[\s,]+/).map(k => k.trim().toUpperCase()).filter(Boolean)));
}

export function splitTags(text: string): string[] {
  return Array.from(new Set(text.split(',').map(t => t.trim().toLowerCase()).filter(Boolean)));
}

export type AssetBody = {
  name: string;
  type: string;
  description: string;
  source_project?: string | null; // left out: keep the source project as it is
  repo_path: string | null;
  used_by: string[];
  tags: string[];
  quality_score: number | null;
  last_validated: string | null;
};

type FormField = Exclude<keyof AssetForm, 'source_fixed'>;
const FORM_FIELDS: FormField[] = ['name', 'type', 'description', 'source_project', 'repo_path',
  'used_by', 'tags', 'quality_score', 'last_validated'];

// The request body from the form, or the first problem with it. The API checks the same and
// more; this only spares a round trip for the plain mistakes. With `only`, fields outside it
// are not checked (an edit leaves them out of what it sends)
export function bodyOf(form: AssetForm, only?: Set<FormField>): { body: AssetBody } | { error: string } {
  const check = (field: FormField) => !only || only.has(field);
  const name = form.name.trim();
  const description = form.description.trim();
  if (check('name') && !name) return { error: 'Give it a name.' };
  if (check('name') && name.length > 100) return { error: 'Keep the name to 100 characters.' };
  if (check('type') && !TYPES.includes(form.type)) return { error: 'Pick a type.' };
  if (check('description') && !description) return { error: 'Say what it is and what it does.' };
  const usedBy = splitKeys(form.used_by);
  const bad = check('used_by') ? usedBy.filter(k => !/^[A-Z]{2,5}$/.test(k)) : [];
  const typed = form.source_project.trim();
  // The keyless source the form was opened with, still there: kept as it is
  const keepSource = form.source_fixed !== '' && typed === form.source_fixed;
  const source = keepSource ? '' : typed.toUpperCase();
  if (check('source_project') && source && !/^[A-Z]{2,5}$/.test(source)) bad.unshift(source);
  if (bad.length) return { error: `Not a project key: ${bad.join(', ')}` };
  if (check('used_by') && usedBy.length > MAX_USED_BY) return { error: `At most ${MAX_USED_BY} projects.` };
  const tags = splitTags(form.tags);
  if (check('tags') && tags.length > MAX_TAGS) return { error: `At most ${MAX_TAGS} tags.` };
  if (check('tags') && tags.some(t => t.length > 40)) return { error: 'Keep each tag to 40 characters.' };
  let quality: number | null = null;
  if (form.quality_score.trim()) {
    quality = Number(form.quality_score);
    if (check('quality_score') && (!Number.isInteger(quality) || quality < 1 || quality > 5)) {
      return { error: 'Quality is 1 to 5.' };
    }
  }
  const validated = form.last_validated.trim();
  if (check('last_validated') && validated && !/^\d{4}-\d{2}-\d{2}$/.test(validated)) {
    return { error: 'Last checked is a date.' };
  }
  return {
    body: {
      name, type: form.type, description,
      ...(keepSource ? {} : { source_project: source || null }),
      repo_path: form.repo_path.trim() || null,
      used_by: usedBy, tags, quality_score: quality,
      last_validated: validated || null,
    },
  };
}

// The fields an edit changed, so a save never rewrites what the form cannot show: a source
// with no key stays unless that field was edited. Each field is compared on its own, as typed
// and as cleaned, so a stored value the form would not accept is left alone until it is edited.
// Nothing changed: an empty body. Projects in Used by that have no key, or were deleted, are
// kept by the API even when Used by is edited.
export function patchOf(initial: AssetForm, form: AssetForm): { body: Partial<AssetBody> } | { error: string } {
  const edited = new Set(FORM_FIELDS.filter(field => form[field] !== initial[field]));
  const next = bodyOf(form, edited);
  if ('error' in next) return next;
  const before = bodyOf(initial, new Set());
  if ('error' in before) return { body: {} }; // not reached: nothing is checked
  const body: Partial<AssetBody> = {};
  for (const field of edited) {
    const key = field as keyof AssetBody;
    if (!(key in next.body)) continue; // the keyless source, kept
    if (JSON.stringify(next.body[key]) !== JSON.stringify(before.body[key])) {
      (body as Record<string, unknown>)[key] = next.body[key];
    }
  }
  return { body };
}

// The registry in a line: how many entries, and how far they reach
export function summaryLine(assets: Pick<ReuseAsset, 'found_in' | 'used_by'>[]): string {
  const several = assets.filter(a => a.found_in.length > 1).length;
  const used = assets.filter(a => a.used_by.length > 0).length;
  return [
    `${assets.length} ${assets.length === 1 ? 'entry' : 'entries'}`,
    several && `${several} found in several projects`,
    used && `${used} used by another project`,
  ].filter(Boolean).join(' · ');
}

export function assetPath(id?: string): string {
  return id ? `/api/reuse/${encodeURIComponent(id)}` : '/api/reuse';
}

export function saveError(status: number | null, detail: string | null): string {
  if (status === 404) return 'That entry is no longer there; the list has been refreshed.';
  if (status === 422 && detail) return detail;
  return 'Could not save the entry.';
}
