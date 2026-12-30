// The Costs page's data and the pure helpers it uses (tested in tests/costs.test.mjs).
// The data is GET /api/costs (src/api/routers/costs.py).

export type CostProject = {
  id: string;
  apex_id: string;
  key: string | null;
  name: string;
  deleted: boolean;
};

// Income Ledger read from Stripe and Gumroad in the window, in US dollars (src/ledger)
export type IncomeFigures = {
  sales_usd: number;
  refunds_usd: number; // refunds and disputes, signed: mostly less than zero, more after a reversal
  fees_usd: number;
  net_usd: number;
  sales: number;
  other_currency: number; // records in another currency, not added in
  partly_refunded: number; // Gumroad sales refunded in part, by an amount it does not give
};

// One Stripe key or the Gumroad token, and how its last read went
export type IncomeSource = {
  source: 'stripe' | 'gumroad';
  account: string;
  name: string;
  configured: boolean; // false: its key was taken out; what it read still counts
  last_run_at: string | null;
  last_ok_at: string | null;
  error: string | null;
  last_read: number | null;
};

export type CostProjectRow = {
  project: CostProject;
  stage: string;
  monthly_cost_usd: number;
  // In its docs: the last 30 days' net income where Ledger reads it, otherwise an estimate
  monthly_revenue_usd: number;
  income: IncomeFigures; // what came in, in the window
  cost_efficiency_flag: string;
  items_monthly_usd: number;
  per_use_items: number;
  model_paid_usd: number;
  model_paid_incomplete: boolean; // its own API key's cost isn't all read yet
  model_plan_usd: number;
};

export type ItemKind = 'recurring' | 'per-use' | 'free' | 'one-time' | 'other';

export type CostItem = {
  id: string;
  project: CostProject;
  name: string;
  type: string;
  kind: ItemKind;
  amount_usd: number | null;
  monthly_usd: number | null;
  billing_date: string | null;
  notes: string | null;
};

export type CostService = {
  id: string;
  project: CostProject;
  name: string;
  tier: string | null;
  monthly_cost_usd: number | null;
  criticality: string | null;
};

export type ModelSpend = {
  project: CostProject | null; // null: belongs to no project, so shared
  provider: string;
  model: string;
  on_plan: boolean; // cost_usd is the list price of runs on a plan: nothing was paid
  runs: number;
  failed: number;
  unpriced: number;
  cost_usd: number;
};

export type CostTotals = {
  projects_monthly_usd: number;
  items_monthly_usd: number;
  revenue_monthly_usd: number;
  model_paid_usd: number;
  model_paid_incomplete: boolean; // some project's is
  model_plan_usd: number;
  shared_model_paid_usd: number;
  income: IncomeFigures;
  shared_income: IncomeFigures; // income of no live project
};

export type Costs = {
  days: number;
  since: string;
  totals: CostTotals;
  projects: CostProjectRow[];
  items: CostItem[];
  services: CostService[];
  models: ModelSpend[];
  income_sources: IncomeSource[];
};

// The windows the page offers for model spend, in days; the API takes 1 to 365
export const WINDOWS = [7, 30, 90];

// Same kinds as ITEM_KINDS in src/api/routers/costs.py, in the order the page shows them
export const KIND_ORDER: ItemKind[] = ['recurring', 'per-use', 'one-time', 'free', 'other'];

export const KIND_LABELS: Record<ItemKind, string> = {
  recurring: 'recurring',
  'per-use': 'per use',
  'one-time': 'one-time',
  free: 'free',
  other: 'other',
};

export const FLAG_COLORS: Record<string, string> = {
  healthy: '#10B981',
  watch: '#F59E0B',
  inefficient: '#EF4444',
};

// The short label for a project: its key, or its APEX id when it has no key
export function projectLabel(project: CostProject | null): string {
  if (!project) return 'shared';
  return project.key || project.apex_id;
}

// A dollar amount for the page: cents always, and more places for an amount under a cent so
// that a cheap model call never shows as $0.00. null is shown as a dash
export function usd(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  const sign = value < 0 ? '-' : '';
  const n = Math.abs(value);
  if (n > 0 && n < 0.0001) return `${sign}<$0.0001`;
  if (n > 0 && n < 0.01) return `${sign}$${n.toPrecision(2).replace(/0+$/, '')}`;
  return `${sign}$${n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

// The query string for GET /api/costs
export function costsQuery(params: { days?: number }): string {
  const q = new URLSearchParams();
  if (params.days) q.set('days', String(params.days));
  const s = q.toString();
  return s ? `?${s}` : '';
}

export type ItemFilter = {
  kind?: ItemKind | 'all';
  project?: string; // a project label, or 'all'
};

export function filterItems(items: CostItem[], filter: ItemFilter): CostItem[] {
  return items.filter(item => {
    if (filter.kind && filter.kind !== 'all' && item.kind !== filter.kind) return false;
    if (filter.project && filter.project !== 'all' && projectLabel(item.project) !== filter.project) return false;
    return true;
  });
}

export function countKinds(items: Pick<CostItem, 'kind'>[]): Record<ItemKind, number> {
  const counts: Record<ItemKind, number> = { recurring: 0, 'per-use': 0, 'one-time': 0, free: 0, other: 0 };
  for (const item of items) counts[KIND_ORDER.includes(item.kind) ? item.kind : 'other'] += 1;
  return counts;
}

// The labels of the projects to offer as filters: every live project, in a stable order
export function projectOptions(rows: Pick<CostProjectRow, 'project'>[]): string[] {
  return Array.from(new Set(rows.map(r => projectLabel(r.project)))).sort();
}

// What a project costs a month as far as APEX knows: the larger of the estimate in its docs
// and what its fixed-price items add up to, so neither a missing estimate nor missing items
// hides a cost. Model spend is not in it: that is for the window, not per month
export function monthlyKnown(row: Pick<CostProjectRow, 'monthly_cost_usd' | 'items_monthly_usd'>): number {
  return Math.max(row.monthly_cost_usd || 0, row.items_monthly_usd || 0);
}

// Projects that cost the most first; a project with nothing recorded last, by name
export function sortProjects<T extends CostProjectRow>(rows: T[]): T[] {
  const weight = (r: CostProjectRow) => monthlyKnown(r) + (r.model_paid_usd || 0);
  return [...rows].sort((a, b) =>
    weight(b) - weight(a)
    || a.project.name.localeCompare(b.project.name)
    || (a.project.id < b.project.id ? -1 : a.project.id > b.project.id ? 1 : 0));
}

// True when a project has nothing recorded at all: no estimate, no items, no model spend (nor
// any still to be read) and no income
export function hasNoCosts(row: CostProjectRow): boolean {
  return !row.monthly_cost_usd && !row.items_monthly_usd && !row.per_use_items
    && !row.model_paid_usd && !row.model_paid_incomplete && !row.model_plan_usd && !hasIncome(row.income);
}

// True when anything came in or went back in the window, in any currency
export function hasIncome(income: IncomeFigures | null | undefined): boolean {
  return !!income && !!(income.sales || income.sales_usd || income.refunds_usd || income.net_usd
    || income.other_currency);
}

// True when anything in US dollars came in or went back: what a dollar figure can show
export function hasUsdIncome(income: IncomeFigures | null | undefined): boolean {
  return !!income && !!(income.sales || income.sales_usd || income.refunds_usd || income.fees_usd
    || income.net_usd);
}

// What else a project's income figure needs said: "3 sales · 1 partly refunded"
export function incomeNote(income: IncomeFigures): string {
  const parts: string[] = [];
  if (income.sales) parts.push(`${income.sales} ${income.sales === 1 ? 'sale' : 'sales'}`);
  // Signed: a refund or dispute that was taken back (a reversal) counts the other way
  if (income.refunds_usd) parts.push(`refunds and disputes ${usd(income.refunds_usd)}`);
  if (income.partly_refunded) parts.push(`${income.partly_refunded} partly refunded`);
  if (income.other_currency) parts.push(`${income.other_currency} in another currency`);
  return parts.join(' · ');
}

// The colour of a net income figure: green only for money made, red for a loss
export function netColor(net: number | null | undefined): string | undefined {
  if (!net || !Number.isFinite(net)) return undefined;
  return net > 0 ? 'var(--success)' : '#EF4444';
}

// How long ago, in the largest whole unit
export function ago(iso: string | null, now: number = Date.now()): string {
  const t = iso ? Date.parse(iso) : NaN;
  if (!Number.isFinite(t)) return 'never';
  const minutes = Math.max(0, Math.floor((now - t) / 60_000));
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} h ago`;
  return `${Math.floor(hours / 24)} d ago`;
}

export type SourceState = { label: string; tone: 'ok' | 'warning' | 'error' | 'muted' };

// How an income source stands: not read yet, its last read failed, read with a note, or read
export function sourceState(s: IncomeSource, now: number = Date.now()): SourceState {
  if (!s.configured) return { label: `key taken out; last read ${ago(s.last_ok_at, now)}`, tone: 'muted' };
  if (!s.last_run_at) return { label: 'not read yet: the hourly read picks it up', tone: 'muted' };
  if (s.error && s.last_run_at !== s.last_ok_at) {
    return { label: `last read failed (${ago(s.last_run_at, now)}): ${s.error}`, tone: 'error' };
  }
  const read = s.last_read === null ? '' : `, ${s.last_read} ${s.last_read === 1 ? 'record' : 'records'}`;
  if (s.error) return { label: `read ${ago(s.last_ok_at, now)}${read}. ${s.error}`, tone: 'warning' };
  return { label: `read ${ago(s.last_ok_at, now)}${read}`, tone: 'ok' };
}

// Model spend split in two: what was paid, and runs on a plan, valued at list price
export function splitModels(models: ModelSpend[]): { paid: ModelSpend[]; plan: ModelSpend[] } {
  const order = (a: ModelSpend, b: ModelSpend) =>
    b.cost_usd - a.cost_usd || b.runs - a.runs
    || `${a.provider}/${a.model}/${projectLabel(a.project)}`.localeCompare(`${b.provider}/${b.model}/${projectLabel(b.project)}`);
  return {
    paid: models.filter(m => !m.on_plan).sort(order),
    plan: models.filter(m => m.on_plan).sort(order),
  };
}

// Which projects' paid model spend is only what is known so far, or null when it is all there:
// their own API keys' cost reports aren't read up to recent days yet, or aren't read at all
export function incompleteNote(rows: Pick<CostProjectRow, 'project' | 'model_paid_incomplete'>[]): string | null {
  const names = rows.filter(r => r.model_paid_incomplete).map(r => projectLabel(r.project)).sort();
  if (names.length === 0) return null;
  return `Not all read yet for ${names.join(', ')}: the API cost report is missing or behind, so what was paid can be more. Ledger's "To fill in" list below says why.`;
}

// Paid model runs that belong to no project: the only shared costs APEX can see so far. Runs on
// a plan cost nothing extra, so they are not costs here (the "On a plan" table lists them)
export function sharedModels(models: ModelSpend[]): ModelSpend[] {
  return models.filter(m => m.project === null && !m.on_plan);
}

// One line about a group of runs: "12 runs, 1 failed, 2 with no cost reported"
export function runsLabel(m: Pick<ModelSpend, 'runs' | 'failed' | 'unpriced'>): string {
  const parts = [`${m.runs} ${m.runs === 1 ? 'run' : 'runs'}`];
  if (m.failed) parts.push(`${m.failed} failed`);
  if (m.unpriced) parts.push(`${m.unpriced} with no cost reported`);
  return parts.join(', ');
}

// How an item's price reads: "$12.00 a year ($1.00 a month)", "$3.00 per use", and so on
export function itemPrice(item: Pick<CostItem, 'type' | 'kind' | 'amount_usd' | 'monthly_usd'>): string {
  const amount = usd(item.amount_usd);
  switch (item.type.trim().toLowerCase()) {
    case 'fixed-monthly': return `${amount} a month`;
    case 'fixed-annual': return `${amount} a year (${usd(item.monthly_usd)} a month)`;
    case 'per-use': return `${amount} per use`;
    case 'free': return 'free';
    case 'one-time': return `${amount} once`;
    default: return item.amount_usd === null ? item.type : `${amount} (${item.type})`;
  }
}
