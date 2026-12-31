// The kill scores on the Reports page (src/api/routers/kill_score.py) and the pure helpers the
// section uses (tested in tests/kill-score.test.mjs). The rules are in src/kill_rules.py.

export type KillPart = {
  id: 'work' | 'money' | 'use' | 'upkeep';
  state: 'judged' | 'unknown' | 'left-out';
  points: number;
  weight: number;
  reason: string;
  evidence: string[];
};

export type KillScore = {
  project: { id: string; apex_id: string; key: string | null; name: string };
  stage: string;
  verdict: string;
  score: number | null; // null: too little data, or a new project
  summary: string;
  parts: KillPart[];
  missing: string[];
  finding: { id: string; status: string; answered_at: string | null } | null;
};

export type KillScores = {
  at: string;
  flag_at: number;
  retire_at: number;
  projects: KillScore[];
  decided: { id: string; apex_id: string; key: string | null; name: string }[];
};

// The verdicts of VERDICTS in src/kill_rules.py, as the page says them
export const VERDICT_LABELS: Record<string, string> = {
  retire: 'consider retiring',
  pause: 'consider pausing',
  simplify: 'consider simplifying',
  keep: 'keep going',
  'too-little-data': 'too little data to judge',
  new: 'too new to judge',
};

export const VERDICT_COLORS: Record<string, string> = {
  retire: '#EF4444',
  pause: '#F59E0B',
  simplify: '#3B82F6',
  keep: '#10B981',
};

export const FLAGGED = ['retire', 'pause', 'simplify'];

export function verdictLabel(verdict: string): string {
  return VERDICT_LABELS[verdict] ?? verdict;
}

// "26 of 35", "not known" or "not counted"
export function partPoints(part: KillPart): string {
  if (part.state === 'judged') return `${Number(part.points.toFixed(1))} of ${part.weight}`;
  return part.state === 'unknown' ? 'not known' : 'not counted';
}

// What the job does with a finding you answered, with the day in the viewer's time zone (or
// timeZone); null while there is nothing to say
export function answeredLine(score: KillScore, timeZone?: string): string | null {
  const finding = score.finding;
  if (!finding?.answered_at || !FLAGGED.includes(score.verdict)) return null;
  const day = new Date(finding.answered_at)
    .toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric', timeZone });
  return `You marked its finding ${finding.status} on ${day}, so APEX doesn't bring it up again for 90 days after that.`;
}

export function killHeadline(scores: KillScores): string {
  const flagged = scores.projects.filter(p => FLAGGED.includes(p.verdict)).length;
  const judged = scores.projects.filter(p => p.score !== null).length;
  if (scores.projects.length === 0) return 'No projects to score.';
  if (judged === 0) return 'No project can be judged yet.';
  const rest = scores.projects.length - judged;
  return `${judged} project${judged === 1 ? '' : 's'} scored: ${flagged || 'none'} worth a decision`
    + (rest ? `. ${rest} can't be judged yet.` : '.');
}
