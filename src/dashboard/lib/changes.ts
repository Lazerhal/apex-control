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

// owner/name from the addresses a project may have: https://github.com/owner/name(.git),
// git@github.com:owner/name(.git) or owner/name. The same as _REPO in src/github_ingest.py
const REPO = /^(?:(?:https?:\/\/)?(?:www\.)?github\.com\/|git@github\.com:)?([a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,38})\/([a-z0-9._-]{1,100}?)(?:\.git)?\/?$/i;

// The pull request or the commit on GitHub, if the project's repo is there
export function changeLink(repo: string | null | undefined, change: ProjectChange): string | null {
  const match = REPO.exec((repo ?? '').trim());
  if (!match || match[2] === '.' || match[2] === '..') return null;
  const place = change.number ? `pull/${change.number}` : `commit/${change.commit}`;
  return `https://github.com/${match[1]}/${match[2]}/${place}`;
}

export function changeFacts(change: ProjectChange): string {
  const files = `${change.files} ${change.files === 1 ? 'file' : 'files'}`;
  const lines = `+${change.added} −${change.deleted}`;
  if (!change.model) return `${files}, ${lines}. Its own title: there is no summary by the local model.`;
  const read = change.files_read < change.files ? ` from ${change.files_read} of them` : '';
  return `${files}, ${lines}. Summed up${read} by ${change.model}.`;
}
