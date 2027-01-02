// The prototype scorecard of each new build on the Projects page: its data and the pure helpers it uses
// (tested in tests/prototype.test.mjs).

// As GET /api/prototype-scores returns it (src/api/routers/prototype_scores.py)
export type PrototypeLine = {
  id: string;
  name: string;
  about: string;
  value: number | null;
  by: 'hunter' | 'apex' | null;
  counts: boolean;
  reason: string;
  evidence: string[];
  worked_out: number | null;
  own_reason: string;
};

export type PrototypeProject = { id: string; apex_id: string; key: string | null; name: string };

export type PrototypeScore = {
  project: PrototypeProject;
  stage: string;
  started: string;
  days: number;
  looked: string | null;
  result: string;
  score: number | null;
  low: number;
  high: number;
  summary: string;
  went_well: string | null;
  holds_back: string | null;
  next_step: string;
  lines: PrototypeLine[];
};

export type PrototypeScores = {
  at: string;
  new_days: number;
  builds: PrototypeScore[];
  unsure: { project: PrototypeProject; why: string }[];
};

// OwnValue's limit on the reason (MAX_REASON in src/prototype_rules.py)
export const REASON_MAX = 300;
export const VALUES = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10];

// By RESULTS in src/prototype_rules.py
export const RESULT_COLORS: Record<string, string> = {
  'went well': '#10B981', mixed: '#3B82F6', 'needs work': '#F59E0B', 'too little to go on': '#6B7280',
};

export function projectName(project: PrototypeProject): string {
  return project.key ?? project.name;
}

export function ageLine(build: PrototypeScore): string {
  if (build.days === 0) return 'first commit today';
  return `first commit ${build.days} ${build.days === 1 ? 'day' : 'days'} ago`;
}

// "Quality 8", or "Speed ?" while it isn't known; a line that doesn't count has none
export function lineShort(line: PrototypeLine): string {
  return `${line.name} ${line.value ?? '?'}`;
}

// Who a value is from, under the line's name
export function valueFrom(line: PrototypeLine): string {
  if (line.by === 'hunter') {
    return line.worked_out === null ? 'yours' : `yours, APEX says ${line.worked_out}`;
  }
  if (!line.counts) return 'doesn’t count';
  return line.by === 'apex' ? 'worked out' : 'not known';
}

// The model's sentences, the good one first. None: the summary says it all
export function modelWords(build: PrototypeScore): string[] {
  return [build.went_well, build.holds_back].filter((said): said is string => Boolean(said));
}

export function unsureLine(scores: PrototypeScores): string | null {
  if (scores.unsure.length === 0) return null;
  const each = scores.unsure.map(one => `${projectName(one.project)} (${one.why})`).join(', ');
  return `APEX can’t tell whether these are new: ${each}.`;
}

// The body for PUT /api/prototype-scores/{project}/{line}
export function ownValuePayload(value: number, reason: string) {
  return { value, reason: Array.from(reason.trim()).slice(0, REASON_MAX).join('') };
}

// The message for a change that failed, from the API's status code (null: it never got an answer)
export function prototypeError(status: number | null): string {
  if (status === 403) return 'Only you can change a scorecard, and this login isn’t the owner’s.';
  if (status === 404) return 'The project is gone. Reload the page.';
  return 'Could not save that. Try again.';
}
