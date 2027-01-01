// An idea's score on the Ideas page: its data and the pure helpers it uses (tested in
// tests/idea-score.test.mjs).

// One factor as GET /api/ideas/{id}/score returns it (IdeaFactor in src/api/idea_score_schemas.py)
export type IdeaFactor = {
  id: string;
  name: string;
  weight: number;
  value: number | null;
  points: number;
  by: 'hunter' | 'model' | null;
  reason: string;
  quote: string | null;
  suggested: number | null;
  suggested_reason: string | null;
  best: string;
  worst: string;
  ask: string;
};

export type IdeaScore = {
  idea_ref: string;
  state: 'none' | 'scored' | 'too-little';
  total: number | null;
  recommendation: string | null;
  low: number | null;
  high: number | null;
  explanation: string | null;
  next_step: string | null;
  factors: IdeaFactor[];
  waiting: boolean;
  asked: boolean;
  questions_open: boolean;
  decided: boolean;
  problem: string | null;
  scored_at: string | null;
};

// OwnValue's limit on the reason (MAX_REASON in src/idea_rules.py)
export const REASON_MAX = 300;
export const VALUES = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10];

export const RECOMMENDATION_COLORS: Record<string, string> = {
  'build now': '#10B981', 'research more': '#3B82F6', backlog: '#F59E0B', reject: '#6B7280',
};

// The line over the factors: what the score is, or why there is none
export function scoreHeadline(score: IdeaScore): string {
  if (score.explanation) return score.explanation;
  return score.waiting ? 'Not scored yet.' : 'Not scored.';
}

// What is going on besides the score itself, or null
export function scoreNote(score: IdeaScore): string | null {
  const parts = [];
  if (score.problem) {
    const text = score.problem.replace(/\.+$/, '');
    parts.push(`The last try gave no score: ${text}.`);
  }
  if (score.waiting && score.questions_open && !score.asked) {
    parts.push('Austin is asking about it: it is scored once that is done, or an hour after your last answer.');
  } else if (score.waiting) {
    parts.push('It waits for the local model: a few minutes, or longer after several tries. Not while APEX is paused or the GPU is held.');
  }
  return parts.length ? parts.join(' ') : null;
}

// Who a value is from, under the factor's name
export function valueFrom(factor: IdeaFactor): string {
  if (factor.by === 'hunter') {
    return factor.suggested === null ? 'yours' : `yours, the model said ${factor.suggested}`;
  }
  return factor.by === 'model' ? 'local model' : 'not known';
}

// 10.5 of 15, without a useless .0
export function factorPoints(factor: IdeaFactor): string {
  return `${Number(factor.points.toFixed(1))} of ${factor.weight}`;
}

// The body for PUT /api/ideas/{id}/score/{factor}
export function ownValuePayload(value: number, reason: string) {
  return { value, reason: Array.from(reason.trim()).slice(0, REASON_MAX).join('') };
}

// The message for a change that failed, from the API's status code (null: it never got an answer)
export function scoreError(status: number | null, detail: string | null = null): string {
  if (status === 403) return 'Only you can change a score, and this login isn’t the owner’s.';
  if (status === 409 && detail) return detail;
  if (status === 404) return 'The idea is gone. Refresh the page.';
  return 'Could not save that. Try again.';
}

// Which answer about an idea's score the list may show. Each call gives a check to make when the
// answer is there: a change counts unless a later change was shown already, and a load counts
// unless any change was shown since it began, as it may not know of that one
export function scoreOrder() {
  let turn = 0;
  const shown = new Map<string, number>();
  return {
    change(id: string): () => boolean {
      const mine = ++turn;
      return () => {
        if (mine < (shown.get(id) ?? 0)) return false;
        shown.set(id, mine);
        return true;
      };
    },
    load(id: string): () => boolean {
      const before = shown.get(id);
      return () => shown.get(id) === before;
    },
  };
}

export type ScoreOrder = ReturnType<typeof scoreOrder>;
