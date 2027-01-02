// Where each idea stands on its way to a first build, on the Ideas page: the data and the pure helpers it
// uses (tested in tests/idea-gates.test.mjs). The API is src/api/routers/idea_gates.py.

export type Step = 'backlog' | 'drop' | 'resume' | 'start';

export type IdeaGate = {
  idea_id: string;
  ref: string;
  title: string;
  status: string;
  score_total: number | null;
  recommendation: string | null;
  stage: 'closed' | 'backlog' | 'idea' | 'asked' | 'spec' | 'repo' | 'github' | 'build' | 'built';
  waits_for: 'you' | 'apex' | null;
  now: string;
  next: string | null;
  request: string | null;
  url: string | null;
  can: Step[];
};

export const STEP_LABELS: Record<Step, string> = {
  start: 'Ask for the first build',
  resume: 'Pick it up again',
  backlog: 'Keep for later',
  drop: 'Drop it',
};

// The line's color: what waits for him stands out
export function gateColor(gate: IdeaGate): string {
  if (gate.waits_for === 'you') return '#F59E0B';
  return gate.stage === 'built' ? '#10B981' : 'var(--text-muted)';
}

export function byIdea(gates: IdeaGate[]): Record<string, IdeaGate> {
  return Object.fromEntries(gates.map(gate => [gate.idea_id, gate]));
}

// The ideas with the status each has by now: a step in Telegram changes it too. The same list when none
// changed, so that nothing is drawn or asked again for it
export function withStatuses<T extends { id: string; status: string }>(ideas: T[], gates: Record<string, IdeaGate>): T[] {
  const moved = (idea: T) => gates[idea.id] !== undefined && gates[idea.id].status !== idea.status;
  return ideas.some(moved) ? ideas.map(i => moved(i) ? { ...i, status: gates[i.id].status } : i) : ideas;
}

export function waitingForYou(gates: Record<string, IdeaGate>): number {
  return Object.values(gates).filter(gate => gate.waits_for === 'you').length;
}

// The pull request's address, if it is one on GitHub
export function pullRequest(gate: IdeaGate): string | null {
  return gate.url && /^https:\/\/github\.com\//.test(gate.url) ? gate.url : null;
}

// What happens next after the first build was asked for
export function startedNote(filed: { key: string }): string {
  return `${filed.key} is filed. The Approvals page shows what Forge would be told; approve it there.`;
}

// The message for a step that failed, from the API's status code (null: it never got an answer). Without an
// answer, or with a server error, the step can have been taken all the same
export function gateError(status: number | null, detail: string | null = null): string {
  if (status === 403) return 'Only you can decide that, and this login isn’t the owner’s.';
  if (status === 409 && detail) return detail;
  if (status === 404) return 'It is gone. Refresh the page.';
  if (status === null || status >= 500) {
    return 'No clear answer came back, so it may have worked. See where it stands before you try again.';
  }
  return 'That didn’t work. Try again.';
}
