// "Work this PC could do" on the Costs page: how well the models on this PC do each kind of work,
// next to Claude (GET /api/costs/local-work, src/api/routers/gpu_backlog.py). Pure helpers, tested
// in tests/local-work.test.mjs.
export type Verdict = 'can_move' | 'uncompared' | 'behind' | 'not_yet' | 'testing';

export type LocalModelMark = {
  model: string;
  verdict: Verdict;
  mark: number | null; // 0 to 1; null until every sample has an answer
  right: number; // samples it has right every time
  rounds: number;
  seconds: number | null; // an answer, on average
};

export type WorkKind = {
  key: string;
  name: string;
  about: string;
  note: string | null;
  samples: number;
  summary: string;
  money: string;
  models: LocalModelMark[]; // the best first
  claude_mark: number | null;
  claude_right: number;
  claude_answers: number | null; // null: its answers can’t be read
  runs_here: number;
  runs_elsewhere: number;
  paid_usd: number;
  on_claude_usd: number;
};

export type LocalWork = {
  on: boolean;
  hours: string;
  days: number;
  rounds: number;
  last_at: string | null;
  last_done: string[];
  last_stopped: string | null;
  last_notes: string[];
  claude: {
    on: boolean;
    model: string;
    tonight_usd: number | null;
    total_usd: number | null;
    night_limit_usd: number;
    total_limit_usd: number;
  };
  kinds: WorkKind[];
};

export type Tone = 'ok' | 'warning' | 'muted';

export const VERDICTS: Record<Verdict, { label: string; tone: Tone }> = {
  can_move: { label: 'As good as Claude', tone: 'ok' },
  uncompared: { label: 'Good, not compared', tone: 'ok' },
  behind: { label: 'Claude is better', tone: 'warning' },
  not_yet: { label: 'Not good enough', tone: 'warning' },
  testing: { label: 'Being tested', tone: 'muted' },
};

// "93%", and a dash while there is no mark
export function markText(mark: number | null): string {
  return mark === null ? '—' : `${Math.round(mark * 100)}%`;
}

// The figures behind a model's mark: "4 of 5 right every time, 3 rounds, 6 s"
export function detailText(m: LocalModelMark, samples: number): string {
  if (m.rounds === 0) return 'no full round yet';
  const speed = m.seconds === null ? '' : `, ${Math.round(m.seconds)} s an answer`;
  return `${m.right} of ${samples} right every time, ${m.rounds} ${m.rounds === 1 ? 'round' : 'rounds'}${speed}`;
}

export function claudeText(row: Pick<WorkKind, 'claude_mark' | 'claude_answers' | 'samples'>): string {
  if (row.claude_answers === null) return 'can’t be read';
  if (row.claude_mark !== null) {
    const part = row.claude_answers < row.samples ? ` on ${row.claude_answers} of ${row.samples}` : '';
    return `${markText(row.claude_mark)}${part}`;
  }
  return row.claude_answers === 0 ? 'no answers' : `${row.claude_answers} of ${row.samples} answered`;
}

// When it works, and what its last round came to
export function stateText(data: Pick<LocalWork, 'on' | 'hours' | 'last_at' | 'last_done' | 'last_stopped' | 'last_notes'>, time: (iso: string) => string): string {
  if (!data.on) return 'Off (GPU_BACKLOG): nothing is tested.';
  const [start, end] = data.hours.split('-');
  const hours = `Works from ${start}:00 to ${end}:00 while nothing else wants the GPU.`;
  if (!data.last_at) return `${hours} No round since APEX started.`;
  const parts = [data.last_done.join(', ') || 'nothing done'];
  if (data.last_stopped) parts.push(`stopped: ${data.last_stopped}`);
  return `${hours} Last round, ${time(data.last_at)}: ${[...parts, ...data.last_notes].join('; ')}.`;
}

// What asking Claude has cost, and its limits
export function claudeState(claude: LocalWork['claude'], usd: (n: number) => string): string {
  if (claude.total_usd === null || claude.tonight_usd === null) {
    return 'What Claude cost can’t be read, so it is asked nothing more.';
  }
  const spent = `${usd(claude.total_usd)} of at most ${usd(claude.total_limit_usd)} spent in all`;
  if (!claude.on) return `Claude isn’t asked (GPU_BACKLOG_CLAUDE is off). ${spent}.`;
  return `${claude.model} is asked too: ${usd(claude.tonight_usd)} of at most ${usd(claude.night_limit_usd)} tonight, ${spent}.`;
}
