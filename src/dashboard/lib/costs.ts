// The Costs page's data and the pure helpers it uses (tested in tests/costs.test.mjs).
// The data is GET /api/costs (src/api/routers/costs.py).

export type CostProject = {
  id: string;
  apex_id: string;
  key: string | null;
  name: string;
  deleted: boolean;
};

export type CostProjectRow = {
  project: CostProject;
  stage: string;
  monthly_cost_usd: number;
  monthly_revenue_usd: number;
  cost_efficiency_flag: string;
  items_monthly_usd: number;
  per_use_items: number;
  model_paid_usd: number;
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
  model_plan_usd: number;
  shared_model_paid_usd: number;
};

export type Costs = {
  days: number;
  since: string;
  totals: CostTotals;
  projects: CostProjectRow[];
  items: CostItem[];
  services: CostService[];
  models: ModelSpend[];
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

// True when a project has nothing recorded at all: no estimate, no items, no model spend
export function hasNoCosts(row: CostProjectRow): boolean {
  return !row.monthly_cost_usd && !row.items_monthly_usd && !row.per_use_items
    && !row.model_paid_usd && !row.model_plan_usd;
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
