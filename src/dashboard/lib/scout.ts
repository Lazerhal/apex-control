// The Scout page's data and the pure helpers it uses (tested in tests/scout.test.mjs).
// Reports are what Scout researched (POST /api/scout/research, /scout in Telegram), stored in
// scout_reports. Answers come from a model reading web pages, so they are shown as plain text.

export type ScoutProject = {
  id: string;
  apex_id: string;
  key: string | null;
  name: string;
};

export type ScoutReport = {
  id: string;
  created_at: string;
  question: string | null; // null for a private report: only the report itself holds it
  project: ScoutProject | null;
  sensitive: boolean; // asked as private: answered offline by the local model alone
  provider_used: string;
  model: string;
  answer_preview: string | null; // null for a private report
  source_count: number;
  fallback_reason: string | null;
  requested_by: string;
  latency_ms: number | null;
};

export type ScoutSource = { title: string; url: string }; // url '': not a link

export type ScoutReportDetail = ScoutReport & {
  question: string;
  answer_preview: string;
  answer: string;
  sources: ScoutSource[];
};

// The API's largest page; the page asks for more as Show more is pressed
export const PAGE = 50;
export const MAX_LIMIT = 200;

export function reportsQuery(params: { project?: string | null; limit?: number }): string {
  const q = new URLSearchParams();
  if (params.project && params.project !== 'all') q.set('project', params.project);
  if (params.limit) q.set('limit', String(Math.min(Math.max(1, params.limit), MAX_LIMIT)));
  const s = q.toString();
  return s ? `?${s}` : '';
}

export function reportPath(id: string): string {
  return `/api/scout/reports/${encodeURIComponent(id)}`;
}

// Where an answer came from, in words
export function providerLabel(report: Pick<ScoutReport, 'provider_used' | 'sensitive'>): string {
  if (report.sensitive) return 'offline, local model';
  if (report.provider_used === 'grok') return 'live web and X, Grok';
  return report.provider_used === 'nvidia' ? 'web + Nemotron' : 'web + local model';
}

export function projectLabel(project: ScoutProject | null): string {
  return project ? project.key || project.apex_id : 'no project';
}

// Words to find in the question or the answer's preview. A private report's text is not in
// the list, so a search never finds it
export function filterReports(reports: ScoutReport[], search: string): ScoutReport[] {
  const words = search.toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) return reports;
  return reports.filter(r => {
    const text = `${r.question ?? ''} ${r.answer_preview ?? ''}`.toLowerCase();
    return words.every(w => text.includes(w));
  });
}

// What the page knows of a question it sent and lost the answer to: when, the reports already
// listed then (null: the list could not be read), who asked (the signed-in user; the page
// does not wait for an answer without it) and the question as sent
export type Waiting = {
  question: string;
  sensitive: boolean;
  since: number;
  known: string[] | null;
  requestedBy: string;
};

// How far the API's clock may run behind the browser's. Generous: a report that was listed
// before the question went out is already left out by its id
export const CLOCK_SKEW_MS = 120_000;

// The stored reports that may answer it, newest first: not on the list of reports from before
// the question, as private as it was, and the same question. A private report's question is not
// in the list, so each new private report is a candidate, and the page checks its question in
// the report itself. Reports someone else asked (Austin in Telegram signs in as its own user)
// never count. Without that earlier list nothing counts: the browser's clock alone cannot tell
// an older answer to the same question from this one.
export function answerCandidates(reports: ScoutReport[], waiting: Waiting): ScoutReport[] {
  const known = waiting.known;
  if (known === null) return [];
  const earliest = waiting.since - CLOCK_SKEW_MS;
  return reports.filter(r =>
    !known.includes(r.id)
    && Date.parse(r.created_at) >= earliest
    && r.requested_by === waiting.requestedBy
    && r.sensitive === waiting.sensitive
    && (r.sensitive || r.question === waiting.question));
}

// A whole report as a row of the list, in the list's own shape: a private report's question
// and preview stay out of the list, as the API leaves them out
export function asListItem(detail: ScoutReportDetail): ScoutReport {
  const { answer: _answer, sources: _sources, ...row } = detail;
  void _answer; void _sources;
  return row.sensitive ? { ...row, question: null, answer_preview: null } : row;
}

// The parts of an answer, with each [n] that names a source made a reference to it, so the page
// can link it. Text stays text; numbers outside the sources stay as written.
export type AnswerPart = { text: string } | { source: number; label: string };

export function answerParts(answer: string, sourceCount: number): AnswerPart[] {
  const parts: AnswerPart[] = [];
  const pattern = /\[(\d{1,3})\]/g;
  let last = 0;
  for (const match of answer.matchAll(pattern)) {
    const n = Number(match[1]);
    if (n < 1 || n > sourceCount) continue;
    const at = match.index ?? 0;
    if (at > last) parts.push({ text: answer.slice(last, at) });
    parts.push({ source: n, label: match[0] });
    last = at + match[0].length;
  }
  if (last < answer.length) parts.push({ text: answer.slice(last) });
  return parts;
}

// A failed research call that may still finish on the server: the browser lost the answer
// (the tunnel or the proxy gave up waiting) but Scout keeps going and stores the report.
// Scout's own failures (502 or 500 with its detail, 4xx) are final.
export function mayStillFinish(status: number | null, detail: string | null): boolean {
  if (status === null) return true; // no answer at all: a network error
  if (status === 504 || status === 524) return true;
  return (status === 500 || status === 502) && !detail;
}

export function researchError(status: number | null, detail: string | null): string {
  if (status === 404) return detail || 'That project no longer exists.';
  if (status === 422) return 'Scout could not take that question. Keep it under 2,000 characters.';
  if (status === 429) return 'Too many questions at once. Try again in a minute.';
  return detail || 'Scout could not answer.';
}

export function seconds(ms: number | null): string {
  if (ms === null || !Number.isFinite(ms)) return '';
  return ms < 1000 ? `${ms} ms` : `${Math.round(ms / 100) / 10} s`;
}
