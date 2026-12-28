// Claude Code's tokens on the Costs page: per project, kind of run, day, model and session, from
// its session logs and its live OpenTelemetry metrics side by side (GET /api/costs/claude-code,
// src/api/routers/claude_tokens.py). Pure helpers, tested in tests/claude-tokens.test.mjs.
import type { CostProject } from './costs';

export type Tokens = {
  input: number; // not read from the cache
  output: number;
  cache_read: number;
  cache_creation: number;
  total: number;
};

export type BySource = { logs: Tokens; live: Tokens };

export type ClaudeTokens = {
  days: number;
  since: string;
  timezone: string;
  logs_state: { on: boolean; folders: string[]; files: number; last_scan_at: string | null; newest_at: string | null };
  live_state: { on: boolean; newest_at: string | null; received_at: string | null };
  totals: BySource;
  projects: (BySource & { project: CostProject | null; sessions: number })[];
  origins: (BySource & { origin: string; sessions: number })[];
  by_day: (BySource & { day: string })[];
  models: (BySource & { model: string })[];
  sessions: (BySource & {
    session: string;
    project: CostProject | null;
    origin: string;
    entrypoint: string | null;
    models: string[];
    first_at: string;
    last_at: string;
    agree: boolean | null;
  })[];
  session_count: number;
  live_unnamed: number; // live tokens with no session id: counted, but in no session
  check: { both: number; logs_only: number; live_only: number; differ: number };
};

// 12.3M, 450k, 980: a dash for none
export function tokenCount(n: number | null | undefined): string {
  if (!n || !Number.isFinite(n) || n <= 0) return '—';
  for (const [size, unit] of [[1e9, 'B'], [1e6, 'M'], [1e3, 'k']] as const) {
    if (n >= size) return `${(n / size).toFixed(1).replace(/\.0$/, '')}${unit}`;
  }
  return String(Math.round(n));
}

// The larger of the two sources' totals: what a row is sorted and sized by
export function size(row: BySource): number {
  return Math.max(row.logs.total, row.live.total);
}

// The parts of a total, for a row's title
export function kindsText(t: Tokens): string {
  return `${tokenCount(t.input)} input, ${tokenCount(t.output)} output, ${tokenCount(t.cache_read)} cache read, ${tokenCount(t.cache_creation)} cache write`;
}

export const ORIGIN_LABELS: Record<string, string> = {
  worker: 'Forge worker',
  forge: 'Forge sessions',
  other: 'Other sessions (yours, Remote Control, Duet)',
};

export function originLabel(origin: string): string {
  return ORIGIN_LABELS[origin] ?? origin;
}

// How each source stands, in a line: what Hunter needs to set if it is off or quiet
export function sourceNotes(data: ClaudeTokens, now: number = Date.now()): { text: string; tone: 'ok' | 'warning' | 'muted' }[] {
  const notes: { text: string; tone: 'ok' | 'warning' | 'muted' }[] = [];
  const logs = data.logs_state;
  if (!logs.on) {
    notes.push({ text: 'Session logs: off (CLAUDE_USAGE_LOGS=off).', tone: 'muted' });
  } else if (logs.folders.length === 0) {
    notes.push({ text: 'Session logs: no log folder found. Set CLAUDE_USAGE_LOGS to Claude Code\'s projects folder.', tone: 'warning' });
  } else if (!logs.last_scan_at) {
    notes.push({ text: 'Session logs: not read yet (every 15 minutes).', tone: 'muted' });
  } else {
    notes.push({ text: `Session logs: ${logs.files} files, last read ${ago(logs.last_scan_at, now)}.`, tone: 'ok' });
  }
  const live = data.live_state;
  if (!live.on) {
    notes.push({ text: 'Live metrics: off until APEX_CLAUDE_OTEL_KEY is set.', tone: 'muted' });
  } else if (!live.received_at) {
    notes.push({ text: 'Live metrics: on, nothing received yet. Check Claude Code\'s OTEL_ settings.', tone: 'warning' });
  } else {
    notes.push({ text: `Live metrics: last received ${ago(live.received_at, now)}.`, tone: 'ok' });
  }
  return notes;
}

// "5 min ago", "3 h ago", "2 days ago"
export function ago(iso: string, now: number = Date.now()): string {
  const minutes = Math.max(0, Math.floor((now - new Date(iso).getTime()) / 60000));
  if (!Number.isFinite(minutes)) return 'at an unknown time';
  if (minutes < 1) return 'just now';
  if (minutes < 90) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 36) return `${hours} h ago`;
  return `${Math.round(hours / 24)} days ago`;
}

// How the two sources compare, in a line
export function checkText(check: ClaudeTokens['check']): string {
  const parts = [`${check.both} in both`];
  if (check.logs_only) parts.push(`${check.logs_only} only in the logs`);
  if (check.live_only) parts.push(`${check.live_only} only live`);
  const differ = check.differ ? `, ${check.differ} differ by more than 5%` : (check.both ? ', all agree' : '');
  return `Sessions: ${parts.join(', ')}${differ}.`;
}

// The days of the window as bars: each day's height a share of the busiest day
export function dayBars(rows: ClaudeTokens['by_day']): { day: string; tokens: number; share: number }[] {
  const most = Math.max(0, ...rows.map(size));
  return rows.map(r => ({ day: r.day, tokens: size(r), share: most ? size(r) / most : 0 }));
}
