// Taking a project out of APEX and bringing it back: the data of the Projects pages and the pure helpers
// they use (tested in tests/removals.test.mjs). The API is src/api/routers/project_removals.py.

export type Removal = {
  description: string; // what it does, as the request says it
  why_not: string | null; // what has to end first
  request: { key: string; approved: boolean } | null; // the one that isn't carried out yet
};

export type RemovedProject = {
  id: string;
  apex_id: string;
  key: string | null;
  name: string;
  type: string;
  stage: string;
  local_path: string | null;
  github_repo: string | null;
  removed_at: string;
  in_the_way: string | null; // why it can't come back now
};

export type Restored = { id: string; key: string | null; name: string; stage: string; ideas_left: string[] };

// What a request that isn't carried out yet waits for, or null
export function removalNote(removal: Removal): string | null {
  const request = removal.request;
  if (!request) return null;
  return request.approved
    ? `${request.key} is approved: the project leaves APEX within a minute, not while APEX is paused.`
    : `${request.key} waits for you: approve it on the Approvals page, then confirm it with the code.`;
}

// The line under a removed project's name
export function removedLine(project: RemovedProject): string {
  const day = new Date(project.removed_at).toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
  const where = [project.local_path, project.github_repo?.replace(/^https:\/\//, '')].filter(Boolean);
  return [`Removed ${day}`, `it was in ${project.stage}`, ...where].join(' · ');
}

// What to say once one is back
export function restoredNote(restored: Restored): string {
  const label = restored.key ? `${restored.name} (${restored.key})` : restored.name;
  return `${label} is back, as it was.${restored.ideas_left.length
    ? ` The idea it came from (${restored.ideas_left.join(', ')}) moved on meanwhile and stays as it is.` : ''}`;
}

// The message for a step that failed, from the API's status code (null: it never got an answer)
export function removalError(status: number | null, detail: string | null = null): string {
  if (status === 403) return 'Only you can remove a project or bring one back, and this login isn’t the owner’s.';
  if (status === 409 && detail) return detail;
  if (status === 404) return 'It isn’t there any more. Refresh the page.';
  return 'That didn’t work. Try again.';
}
