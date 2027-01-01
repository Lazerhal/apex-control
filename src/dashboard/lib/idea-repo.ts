// From an idea's approved spec to a repo and a project, on the Ideas page: its data and the pure helpers
// it uses (tested in tests/idea-repo.test.mjs). The API is src/api/routers/idea_repos.py.

export type RepoRequest = {
  key: string;
  level: string;
  approved: boolean;
  step: 'scaffold' | 'github';
  description: string;
};

export type RepoProject = {
  id: string;
  key: string | null;
  name: string;
  local_path: string | null;
  github_repo: string | null;
};

export type IdeaRepo = {
  idea_ref: string;
  state: 'no_spec' | 'ready' | 'made';
  project: RepoProject | null;
  request: RepoRequest | null;
  failed: { key: string; said: string } | null; // the last request, when it failed and no other is under way
};

export type RepoPreview = {
  name: string;
  key: string;
  type: string;
  guessed_type: boolean;
  folder: string;
  description: string;
  files: { path: string; text: string }[];
  types: { type: string; about: string }[];
  contents: string; // a fingerprint of the files
};

// What Hunter may choose. The API checks each
export type RepoForm = { name: string; key: string; type: string; folder: string };

export function formOf(preview: RepoPreview): RepoForm {
  return { name: preview.name, key: preview.key, type: preview.type, folder: preview.folder };
}

// What a changed form asks to see. A type he hasn't touched stays a guess
export function chosen(preview: RepoPreview, form: RepoForm): RepoForm {
  return preview.guessed_type && form.type === preview.type ? { ...form, type: '' } : form;
}

// What asks for exactly what was shown: the API refuses it if the files would be others by now. A type that
// was guessed stays a guess
export function askFor(preview: RepoPreview): RepoForm & { seen: string } {
  return { ...chosen(preview, formOf(preview)), seen: preview.contents };
}

export function sameForm(one: RepoForm, other: RepoForm): boolean {
  return one.name.trim() === other.name.trim() && one.key.trim().toUpperCase() === other.key.trim().toUpperCase()
    && one.type === other.type && one.folder.trim() === other.folder.trim();
}

// The line beside the heading: where the repo stands
export function repoHeadline(repo: IdeaRepo): string {
  if (repo.project) return `${repo.project.key ?? repo.project.name}${repo.project.local_path ? `, in ${repo.project.local_path}` : ''}`;
  return repo.request || repo.failed ? '' : 'None yet.';
}

// The request that isn't carried out yet, or null
export function repoRequestNote(repo: IdeaRepo): string | null {
  const request = repo.request;
  if (!request) return null;
  const what = request.step === 'github' ? 'Putting it on GitHub' : 'Making it';
  return request.approved
    ? `${what} starts within a minute, not while APEX is paused.`
    : `${what} waits for you: approve ${request.key} on the Approvals page, then confirm it with the code.`;
}

// Why the last request came to nothing, or null
export function repoFailedNote(repo: IdeaRepo): string | null {
  return repo.failed && !repo.request ? `${repo.failed.key}: ${repo.failed.said}` : null;
}

// What happens next after a request was filed
export function repoFiledNote(filed: { key: string; level: string }): string {
  if (filed.level === 'L1') {
    return `${filed.key} is filed, but these are at L1 (suggest only) after a failure or a correction, so APEX won’t do it. Send Austin /promote idea.scaffold, then ask again.`;
  }
  return `${filed.key} is filed. Approve it on the Approvals page and confirm it with the code.`;
}

// The message for a step that failed, from the API's status code (null: it never got an answer)
export function repoError(status: number | null, detail: string | null = null): string {
  if (status === 403) return 'Only you can ask for a repo, and this login isn’t the owner’s.';
  if ((status === 409 || status === 422) && detail) return detail;
  if (status === 422) return 'The API refused one of the values.';
  if (status === 404) return 'It is gone. Refresh the page.';
  return 'That didn’t work. Try again.';
}
