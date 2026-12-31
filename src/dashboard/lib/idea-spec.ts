// An idea's build spec on the Ideas page: its data and the pure helpers it uses (tested in
// tests/idea-spec.test.mjs).

// One version as GET /api/ideas/{id}/spec returns it (SpecVersion in src/api/idea_spec_schemas.py)
export type SpecVersion = {
  number: number;
  by: 'model' | 'hunter';
  at: string | null;
  comment: string | null;
};

export type SpecVersionText = SpecVersion & { text: string };

export type IdeaSpec = {
  idea_ref: string;
  idea_status: string;
  state: 'none' | 'ready' | 'approved';
  closed: boolean;
  now: SpecVersionText | null;
  missing: string[];
  approved_at: string | null;
  earlier: SpecVersion[];
  request: { key: string; level: string; approved: boolean; comment: string | null } | null;
};

// What POST .../build and .../spec/redraft answer (IdeaBuildFiled in src/api/schemas.py)
export type SpecFiled = { key: string; level: string; status: string };

// The API's limits (MAX_SPEC_CHARS and MAX_COMMENT_CHARS in src/idea_spec.py)
export const SPEC_MAX = 20_000;
export const COMMENT_MAX = 2_000;

// The line beside the heading: where the spec stands
export function specHeadline(spec: IdeaSpec): string {
  if (!spec.now) {
    if (spec.request) return '';
    return spec.closed ? 'None was written.' : 'None yet.';
  }
  const version = `version ${spec.now.number}`;
  if (spec.state === 'approved') return `${version}, approved by you`;
  return spec.closed ? version : `${version}, waits for your approval`;
}

// Why it can't be approved yet, or null
export function missingNote(spec: IdeaSpec): string | null {
  if (!spec.missing.length || spec.closed) return null;
  return `Nothing yet under: ${spec.missing.join(', ')}. Fill that in (“None” will do) or ask for another draft, then you can approve it.`;
}

// The draft that was asked for and isn't there yet, or null
export function requestNote(spec: IdeaSpec): string | null {
  if (!spec.request) return null;
  const what = spec.now ? 'Another draft' : 'A draft';
  const comment = spec.request.comment ? ` (“${spec.request.comment}”)` : '';
  return spec.request.approved
    ? `${what} is on its way${comment}: the local model looks every 5 minutes, not while APEX is paused or the GPU is held.`
    : `${what} was asked for${comment}: ${spec.request.key} waits for your OK on the Approvals page.`;
}

// What happens next after a request was filed
export function filedNote(filed: SpecFiled): string {
  if (filed.level === 'L1') {
    return `${filed.key} is filed, but these are at L1 (suggest only) after a failure or a correction, so APEX won’t draft it. Send Austin /promote idea.to_spec, then ask again.`;
  }
  return filed.status === 'approved'
    ? `${filed.key} is approved: the local model starts within 5 minutes.`
    : `${filed.key} is filed. Approve it on the Approvals page and the local model starts.`;
}

// Who wrote a version and what for, e.g. Version 2, by the local model, after “make it smaller”
export function versionLine(version: SpecVersion): string {
  const by = version.by === 'hunter' ? 'in your words' : 'by the local model';
  return `Version ${version.number}, ${by}${version.comment ? `, after “${version.comment}”` : ''}`;
}

// What is wrong with a spec that is being edited, or null when it can be saved
export function specFormError(text: string): string | null {
  if (!text.trim()) return 'The spec is empty.';
  const length = Array.from(text.trim()).length;
  if (length > SPEC_MAX) return `Keep the spec to ${SPEC_MAX.toLocaleString('en-US')} characters: it has ${length.toLocaleString('en-US')}.`;
  return null;
}

// The message for a change that failed, from the API's status code (null: it never got an answer)
export function specError(status: number | null, detail: string | null = null): string {
  if (status === null) return 'No answer came back, so it may have worked. Refresh to see before you try again.';
  if (status === 403) return 'Only you can change or approve a spec, and this login isn’t the owner’s.';
  if (status === 409 && detail) return detail;
  if (status === 404) return 'It is gone. Refresh the page.';
  if (status === 422) return 'The API refused the text. Check it for characters that can’t be saved.';
  return 'Could not save that. Try again.';
}
