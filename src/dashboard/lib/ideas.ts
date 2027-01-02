// The Ideas page's data and the pure helpers it uses (tested in tests/ideas.test.mjs).

// One field of an idea: Hunter's own words (said) or the local model's guess
export type IntakeField = {
  name: string;
  label: string;
  value: string | null;
  source: 'said' | 'guess' | null;
};

// What Austin's questions made of an idea (src/idea_intake.py)
export type IdeaIntake = {
  status: 'to_read' | 'asking' | 'to_finish' | 'done';
  stopped: boolean;
  asked: boolean; // false when fields were only set by hand
  fields: IntakeField[];
  question: { number: number; total: number; text: string } | null;
};

// One idea as GET /api/ideas returns it (IdeaResponse in src/api/schemas.py)
export type Idea = {
  id: string;
  title: string;
  raw_description: string;
  score_total: number | null;
  recommendation: string | null;
  status: string;
  source: string;
  created_at: string;
  // null for an idea that was never read or asked about
  intake: IdeaIntake | null;
};

// IdeaCreate's limit on the title (src/api/schemas.py), counted in characters as Python counts them
export const TITLE_MAX = 120;

export type SortMode = 'newest' | 'score';

// Python counts code points, so an emoji is one character there but two in a JS string's length
export function charCount(text: string): number {
  return Array.from(text).length;
}

// Text the API refuses with a 422: a null character, or half of a surrogate pair
// (the same checks as _check_text in src/api/schemas.py)
export function hasUnstorableText(text: string): boolean {
  for (let i = 0; i < text.length; i++) {
    const code = text.charCodeAt(i);
    if (code === 0) return true;
    if (code >= 0xd800 && code <= 0xdbff) {
      const next = text.charCodeAt(i + 1);
      if (next >= 0xdc00 && next <= 0xdfff) {
        i++;
        continue;
      }
      return true;
    }
    if (code >= 0xdc00 && code <= 0xdfff) return true;
  }
  return false;
}

// What is wrong with the new-idea form, or null when it can be sent
export function ideaFormError(form: { title: string; description: string }): string | null {
  const title = form.title.trim();
  const description = form.description.trim();
  if (!title) return 'Give the idea a title.';
  if (charCount(title) > TITLE_MAX) return `Keep the title to ${TITLE_MAX} characters.`;
  if (!description) return 'Describe the idea in a sentence or two.';
  if (hasUnstorableText(title) || hasUnstorableText(description)) {
    return 'The idea has a character that can’t be saved. Retype it and try again.';
  }
  return null;
}

// The body for POST /api/ideas; the page always marks the source as the dashboard. ask: Austin asks
// in Telegram about what the idea leaves out
export function ideaPayload(form: { title: string; description: string }) {
  return { title: form.title.trim(), raw_description: form.description.trim(), source: 'dashboard', ask: true };
}

// Nothing more is asked about an idea that moved on (MOVED_ON in src/idea_intake.py)
const MOVED_ON = ['promoted', 'archived', 'rejected', 'killed'];

// Where the questions about an idea stand, in one line. Its ref in Telegram is the start of its id
export function intakeState({ id, status, intake }: { id: string; status: string; intake: IdeaIntake }): string {
  if (MOVED_ON.includes(status)) return `The idea is ${status}: nothing more is asked about it.`;
  if (intake.status === 'to_read') return 'The local model reads it, then Austin asks in Telegram about what it leaves out.';
  if (intake.question) {
    return `Austin waits in Telegram for your answer to question ${intake.question.number} of ${intake.question.total}: ${intake.question.text}`;
  }
  if (intake.status === 'to_finish') return 'All questions are answered; the last gaps are being filled in.';
  const open = intake.fields.filter(f => f.source !== 'said').length;
  if (open === 0) return 'You have said something about every part.';
  const ask = `Send Austin /idea ${id.replaceAll('-', '').slice(0, 6)} ask`;
  if (intake.stopped) return `You stopped the questions. ${ask} to go on.`;
  return intake.asked ? `The questions are over. ${ask} to go on.` : `Austin never asked about this one. ${ask} to start.`;
}

// The message for a failed save, from the API's status code (null when the request never got an answer)
export function saveError(status: number | null): string {
  if (status === 422) return 'The API refused the idea. Check the title and description and try again.';
  if (status === 429) return 'Too many saves at once. Wait a minute and try again.';
  return 'Could not save the idea. Try again.';
}

// The status chips: "new" first, since that is where ideas start, then the rest in A to Z order. The chip
// that is picked stays when its last idea moved on, so that the list never filters without a word
export function statusOptions(ideas: Pick<Idea, 'status'>[], picked = 'all'): string[] {
  const statuses = Array.from(new Set([...ideas.map(i => i.status), ...(picked === 'all' ? [] : [picked])]));
  return statuses.sort((a, b) => {
    if (a === b) return 0;
    if (a === 'new') return -1;
    if (b === 'new') return 1;
    return a.localeCompare(b);
  });
}

export function filterIdeas<T extends Idea>(ideas: T[], filter: { status: string; search: string }): T[] {
  const words = filter.search.toLowerCase().split(/\s+/).filter(Boolean);
  return ideas.filter(idea => {
    if (filter.status !== 'all' && idea.status !== filter.status) return false;
    if (words.length) {
      const text = [idea.title, idea.raw_description, idea.recommendation ?? ''].join(' ').toLowerCase();
      if (!words.every(w => text.includes(w))) return false;
    }
    return true;
  });
}

function time(iso: string): number {
  const t = Date.parse(iso);
  return Number.isNaN(t) ? 0 : t;
}

// Newest first, or highest score first with unscored ideas after the scored ones;
// the newer idea and then the id settle ties, so the order never jumps between refreshes
export function sortIdeas<T extends Idea>(ideas: T[], mode: SortMode): T[] {
  return [...ideas].sort((a, b) => {
    if (mode === 'score') {
      const sa = a.score_total;
      const sb = b.score_total;
      if (sa !== sb) {
        if (sa === null) return 1;
        if (sb === null) return -1;
        return sb - sa;
      }
    }
    const byTime = time(b.created_at) - time(a.created_at);
    if (byTime !== 0) return byTime;
    return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
  });
}

export function countIdeas(ideas: Pick<Idea, 'status' | 'score_total'>[]) {
  return {
    total: ideas.length,
    new: ideas.filter(i => i.status === 'new').length,
    scored: ideas.filter(i => i.score_total !== null).length,
  };
}

// The first max characters of a description on one line, with an ellipsis when it was cut
export function excerpt(text: string, max = 160): string {
  const flat = text.replace(/\s+/g, ' ').trim();
  const chars = Array.from(flat);
  if (chars.length <= max) return flat;
  return chars.slice(0, max).join('').trimEnd() + '…';
}

// How long ago something happened, in the largest whole unit
export function ago(iso: string, now: number = Date.now()): string {
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return '';
  const seconds = Math.max(0, Math.floor((now - t) / 1000));
  if (seconds < 60) return 'just now';
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  return `${days}d ago`;
}
