// The machine shop's part of the Ventures page and the pure helpers it uses (tested in
// tests/venture-shop.test.mjs). GET /api/ventures/shop gives it (src/api/routers/venture_shop.py).
import type { VentureDraft } from './ventures';

export type ShopFacts = { name: string; work: string; machines: string; area: string; more: string; signature: string };
export type AskKind = 'reply' | 'followup' | 'intro';
export type ShopAsk = { kind: AskKind; who: string; theirs: string; say: string; follows: string };
export type ShopJob = { id: number; kind_name: string; since: string; problem: string | null; ask: ShopAsk };
export type Shop = { facts: ShopFacts | null; problem: string | null; missing: string[]; jobs: ShopJob[] };

// Each fact's field, with the longest text the API takes (Facts in src/ventures/shop.py)
export const FACT_FIELDS: { name: keyof ShopFacts; label: string; hint: string; max: number; rows: number }[] = [
  { name: 'name', label: 'The shop’s name', hint: 'As customers know it', max: 200, rows: 1 },
  { name: 'work', label: 'What it makes', hint: 'The kinds of parts and jobs you take, and the ones you don’t', max: 2_000, rows: 3 },
  { name: 'machines', label: 'Its machines', hint: 'Each with what matters to a customer, such as its travel', max: 2_000, rows: 3 },
  { name: 'area', label: 'Its area', hint: 'Where it is, and how far you deliver', max: 500, rows: 1 },
  { name: 'more', label: 'What else a draft may say', hint: 'Materials, tolerances you hold, how you quote, usual lead times', max: 2_000, rows: 3 },
  { name: 'signature', label: 'How you sign', hint: 'Goes under each draft as it is, with your phone number if you like', max: 500, rows: 3 },
];

export const ASK_KINDS: { kind: AskKind; label: string }[] = [
  { kind: 'reply', label: 'Reply to a lead' },
  { kind: 'followup', label: 'Follow-up' },
  { kind: 'intro', label: 'First message to a business' },
];
export const WHO_MAX = 120;
export const THEIRS_MAX = 6_000;
export const SAY_MAX = 2_000;

export const NO_FACTS: ShopFacts = { name: '', work: '', machines: '', area: '', more: '', signature: '' };
export const NO_ASK: ShopAsk = { kind: 'reply', who: '', theirs: '', say: '', follows: '' };

// In characters as Python counts them
const length = (value: string) => Array.from(value.trim()).length;

// What is missing in what he asks for, or null when it can be sent. The API checks the same
export function askError(ask: ShopAsk): string | null {
  if (ask.kind === 'reply' && !ask.theirs.trim()) return 'Paste the message to reply to.';
  if (ask.kind === 'followup' && !ask.follows.trim() && !ask.theirs.trim()) return 'Name the draft it follows up on, or paste the last message.';
  if (ask.kind === 'intro' && !ask.who.trim()) return 'Name the business it is for.';
  if (ask.kind === 'intro' && !ask.say.trim()) return 'Say in a few words what it should be about.';
  if (length(ask.who) > WHO_MAX) return `Keep the name to ${WHO_MAX} characters.`;
  if (length(ask.theirs) > THEIRS_MAX) return `Keep their message to ${THEIRS_MAX.toLocaleString('en-US')} characters: paste the part that matters.`;
  if (length(ask.say) > SAY_MAX) return `Keep your own words to ${SAY_MAX.toLocaleString('en-US')} characters.`;
  return null;
}

// Whether the form holds something he typed, which another message would write over
export function typed(ask: ShopAsk): boolean {
  return [ask.who, ask.theirs, ask.say].some(text => text.trim() !== '');
}

// What POST /api/ventures/shop/drafts takes. Only a follow-up names an earlier draft
export function askBody(ask: ShopAsk): ShopAsk {
  return {
    kind: ask.kind, who: ask.who.trim(), theirs: ask.theirs.trim(), say: ask.say.trim(),
    follows: ask.kind === 'followup' ? ask.follows.trim() : '',
  };
}

export function factsError(facts: ShopFacts): string | null {
  const long = FACT_FIELDS.find(field => length(facts[field.name]) > field.max);
  return long ? `${long.label} is too long: at most ${long.max.toLocaleString('en-US')} characters.` : null;
}

// What PUT /api/ventures/shop/facts takes. The API counts the characters before it trims them
export function factsBody(facts: ShopFacts): ShopFacts {
  return Object.fromEntries(Object.entries(facts).map(([name, value]) => [name, value.trim()])) as ShopFacts;
}

// The shop's approved drafts, which a follow-up can name
export function followable(drafts: Pick<VentureDraft, 'key' | 'role' | 'state' | 'kind_name' | 'where'>[]): { key: string; label: string }[] {
  return drafts
    .filter(d => d.role === 'cro' && (d.state === 'ready' || d.state === 'posted'))
    .map(d => ({ key: d.key, label: `${d.kind_name}. ${d.where.replace(/\. You send it yourself[^]*$/, '')}` }));
}

// The places in a draft that wait for him: [fill in: the price], [check: We can do that.]
// (MARK in src/ventures/drafts.py)
export function openPlaces(draft: Pick<VentureDraft, 'text' | 'subject'>): number {
  return (`${draft.subject ?? ''}\n${draft.text}`.match(/\[(?:fill in|check): [^[\]]+\]/g) ?? []).length;
}

// The message for a call that failed, from the API's status code (null: no answer came)
export function shopError(what: string, status: number | null, detail: string | null): string {
  if (status === null) return `No answer came back, so I can’t tell whether that worked. Refresh before you ${what} again.`;
  if (status === 403) return 'The shop’s part is only for the owner’s login.';
  if (detail) return detail.endsWith('.') ? detail : `${detail}.`;
  if (status === 422) return 'The API refused the words. Check them for characters that can’t be saved.';
  return `Could not ${what}. Try again.`;
}
