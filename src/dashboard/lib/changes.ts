// What was merged into a project lately, as GET /api/projects/{id}/changes gives it
// (src/scribe/diff_summary.py). Kept free of React so it can be tested on its own.

export type ProjectChange = {
  commit: string;
  number: number | null;
  title: string;
  merged_at: string;
  files: number;
  files_read: number;
  added: number;
  deleted: number;
  headline: string;
  points: string[];
  model: string | null; // null: only the change's own title, no model's words
};

export const CHANGES_DAYS = 30;
export const CHANGES_SHOWN = 5;

export function changeName(change: ProjectChange): string {
  return change.number ? `#${change.number}` : change.commit.slice(0, 7);
}

// The pull request or the commit on GitHub, if the project's repo is there
export function changeLink(repo: string | null | undefined, change: ProjectChange): string | null {
  const match = /^https:\/\/github\.com\/([\w.-]+\/[\w.-]+?)(?:\.git)?\/?$/.exec(repo ?? '');
  if (!match) return null;
  const place = change.number ? `pull/${change.number}` : `commit/${change.commit}`;
  return `https://github.com/${match[1]}/${place}`;
}

export function changeFacts(change: ProjectChange): string {
  const files = `${change.files} ${change.files === 1 ? 'file' : 'files'}`;
  const lines = `+${change.added} −${change.deleted}`;
  if (!change.model) return `${files}, ${lines}. Its own title: the local model gave no summary that passed the checks.`;
  const read = change.files_read < change.files ? ` from ${change.files_read} of them` : '';
  return `${files}, ${lines}. Summed up${read} by ${change.model}.`;
}
