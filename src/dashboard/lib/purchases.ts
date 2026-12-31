// The Costs page's "Bought once" section: its data and the pure helpers it uses (tested in
// tests/purchases.test.mjs). The API keeps the purchases (src/ledger/purchases.py).

export type PurchaseProject = { id: string; apex_id: string; key: string | null; name: string };

// One purchase as GET /api/ledger/purchases returns it (PurchaseItem in src/api/ledger_schemas.py)
export type Purchase = {
  id: string;
  project: PurchaseProject | null; // null: shared
  bought_on: string;
  shop: string;
  amount_usd: number;
  tax_usd: number | null;
  note: string | null;
  source: string;
  created_at: string;
};

export type Purchases = {
  days: number;
  since: string;
  timezone: string; // APEX_TIMEZONE
  total_usd: number;
  count: number;
  projects: { project: PurchaseProject | null; total_usd: number; count: number }[];
  items: Purchase[];
};

export type PurchaseForm = { project: string; bought_on: string; shop: string; amount: string; tax: string; note: string };

export type PurchaseBody = {
  project: string | null;
  bought_on: string;
  shop: string;
  // As text, so a price is never rounded on its way
  amount_usd: string;
  tax_usd: string | null;
  note: string | null;
  source: 'dashboard';
};

// The limits of PurchaseCreate (src/api/ledger_schemas.py), checked in the tests
export const SHOP_MAX = 100;
export const NOTE_MAX = 500;

// How far back the section looks. The last one is longer than any day the API takes
export const SPANS = [
  { days: 90, label: 'the last 90 days' },
  { days: 365, label: 'the last year' },
  { days: 36_500, label: 'everything' },
];

function spanLabel(days: number): string {
  return SPANS.find(s => s.days === days)?.label ?? `the last ${days} days`;
}

// The span to show once something bought on that day was booked: the one shown, or the first longer
// one that the day is in. The days are YYYY-MM-DD; a span is today and the days before it
export function spanWith(day: string, today: string, shown: number): number {
  const back = Math.round((Date.parse(today) - Date.parse(day)) / 86_400_000);
  return SPANS.find(s => s.days >= shown && back < s.days)?.days ?? shown;
}

// How many more rows "Show more" asks for: LISTED in src/ledger/purchases.py, up to its MOST_LISTED
export const ROWS = 200;
export const ROWS_MAX = 5000;

export function purchasesPath(days: number, rows: number = ROWS): string {
  return `/api/ledger/purchases?days=${days}&most=${Math.min(rows, ROWS_MAX)}`;
}

export function emptyPurchaseForm(today: string): PurchaseForm {
  return { project: '', bought_on: today, shop: '', amount: '', tax: '', note: '' };
}

// The day it is for APEX, which the API goes by, as YYYY-MM-DD; this browser's until the list is there
export function apexDay(now: Date, data: Purchases | null): string {
  const parts = new Intl.DateTimeFormat('en-US', { timeZone: data?.timezone, year: 'numeric', month: '2-digit', day: '2-digit' })
    .formatToParts(now);
  return ['year', 'month', 'day'].map(type => parts.find(part => part.type === type)?.value).join('-');
}

// The list with what was just booked in it, where it belongs, and in its totals. A day before the
// list's first is left out: the longer list is on its way
export function withBooked(data: Purchases, booked: Purchase): Purchases {
  if (booked.bought_on < data.since || data.items.some(item => item.id === booked.id)) return data;
  const at = data.items.findIndex(item => item.bought_on <= booked.bought_on);
  const items = at < 0 ? [...data.items, booked] : [...data.items.slice(0, at), booked, ...data.items.slice(at)];
  const cents = (value: number) => Math.round(value * 100) / 100;
  const mine = (total: { project: PurchaseProject | null }) => total.project?.id === booked.project?.id;
  const projects = data.projects.some(mine)
    ? data.projects.map(p => (mine(p) ? { ...p, total_usd: cents(p.total_usd + booked.amount_usd), count: p.count + 1 } : p))
    : [...data.projects, { project: booked.project, total_usd: booked.amount_usd, count: 1 }];
  return { ...data, items, projects, count: data.count + 1, total_usd: cents(data.total_usd + booked.amount_usd) };
}

// "$1,234.50" or "12.5" as a plain number in text, or null when it is not one
export function plainAmount(text: string): string | null {
  const found = /^\$?\s*(\d{1,3}(?:,\d{3})+|\d{1,8})(\.\d{1,2})?$/.exec(text.trim());
  return found && found[1].replaceAll(',', '') + (found[2] ?? '');
}

// The form as the API takes it, or what is wrong with it
export function purchaseBodyOf(form: PurchaseForm): { body: PurchaseBody } | { error: string } {
  const amount = plainAmount(form.amount);
  if (amount === null || Number(amount) === 0) return { error: 'Give what was paid in US dollars, like 22.19.' };
  const shop = form.shop.trim();
  if (!shop) return { error: 'Say where it was bought, or what it is.' };
  if (!form.bought_on) return { error: 'Pick the day it was bought.' };
  const tax = form.tax.trim() ? plainAmount(form.tax) : null;
  if (form.tax.trim() && tax === null) return { error: 'Give the tax in US dollars, like 1.69, or leave it empty.' };
  if (tax !== null && Number(tax) > Number(amount)) return { error: 'The tax is more than what was paid. What was paid includes it.' };
  return {
    body: {
      project: form.project || null, bought_on: form.bought_on, shop, amount_usd: amount, tax_usd: tax,
      note: form.note.trim() || null, source: 'dashboard',
    },
  };
}

export function boughtFor(project: PurchaseProject | null): string {
  return project ? project.key || project.apex_id : 'shared';
}

// "$41.19 in 2 purchases (the last year): APX $22.19, shared $19.00"
export function totalText(data: Purchases, usd: (value: number) => string): string {
  if (!data.count) return `Nothing booked (${spanLabel(data.days)}).`;
  const each = data.projects.map(p => `${boughtFor(p.project)} ${usd(p.total_usd)}`).join(', ');
  return `${usd(data.total_usd)} in ${data.count === 1 ? '1 purchase' : `${data.count} purchases`} (${spanLabel(data.days)}): ${each}`;
}

// The message for a call that failed, from the API's status code (null: no answer) and its own words
export function purchaseError(what: string, status: number | null, detail: string | null): string {
  if (detail && (status === 409 || status === 422)) return `${detail}.`;
  if (status === 422) return 'The API refused it. Check the fields and try again.';
  if (status === 429) return 'Too many at once. Wait a minute and try again.';
  // It may have been stored all the same
  if (status === null || status >= 500) return `Could not ${what}, or its answer got lost. Check the list before you try again.`;
  return `Could not ${what}. Try again.`;
}
