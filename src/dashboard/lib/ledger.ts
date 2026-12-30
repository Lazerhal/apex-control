// Ledger's register on the Costs page: every project's costs, dependencies and status
// (GET /api/ledger), and the pure helpers the section uses (tested in tests/ledger.test.mjs).
// A value nobody has entered is unknown, never guessed: the API lists each one to fill in.
import { usd } from './costs';

export type LedgerProject = {
  id: string;
  apex_id: string;
  key: string | null;
  name: string;
};

export type MoneyStatus = 'unknown' | 'nothing' | 'no-income' | 'covered' | 'short';

export type LedgerGap = {
  field: string;
  text: string;
  project: LedgerProject | null;
  vendor_id: string | null;
};

export type LedgerDependency = {
  project: LedgerProject;
  vendor_id: string;
  vendor: string;
  category: string;
  vendor_status: string;
  purpose: string | null;
  criticality: string;
  status: string;
  share_pct_set: number | null;
  share_pct: number;
  monthly_usd: number | null;
  docs_monthly_usd: number | null;
  docs_differ: boolean;
};

export type LedgerProjectRow = {
  project: LedgerProject;
  status: {
    stage: string;
    status_note: string | null;
    updated_at: string | null;
    money: MoneyStatus;
    cost_efficiency_flag: string;
  };
  vendors_monthly_usd: number;
  docs_monthly_usd: number;
  docs_covered: number;
  model_paid_usd: number;
  total_monthly_usd: number;
  income_net_usd: number;
  has_income: boolean;
  net_usd: number;
  unknown: number;
  dependencies: LedgerDependency[];
  gaps: LedgerGap[];
};

export type LedgerVendor = {
  id: string;
  name: string;
  category: string;
  plan: string | null;
  billing: string | null;
  amount_usd: number | null;
  monthly_usd: number | null;
  renews_on: string | null;
  status: string;
  notes: string | null;
  source: string;
  shared_pct: number;
  projects: { project: LedgerProject; status: string; share_pct: number }[];
  created_at: string | null;
  updated_at: string | null;
};

export type LedgerRenewal = {
  vendor_id: string;
  vendor: string;
  renews_on: string;
  days: number;
  amount_usd: number | null;
  billing: string | null;
};

export type Ledger = {
  days: number;
  since: string;
  today: string;
  totals: {
    vendors_monthly_usd: number;
    shared_monthly_usd: number;
    shared_unknown: number;
    projects_monthly_usd: number;
    model_paid_usd: number;
    income_net_usd: number;
    unknown: number;
    gaps: number;
  };
  projects: LedgerProjectRow[];
  vendors: LedgerVendor[];
  renewals: LedgerRenewal[];
  gaps: LedgerGap[];
};

// The same lists as src/ledger/rules.py (checked in the tests)
export const CATEGORIES = ['hosting', 'database', 'payments', 'email', 'analytics', 'monitoring', 'ai',
  'code', 'domain', 'network', 'messaging', 'security', 'marketing', 'self-hosted', 'other'];
export const BILLING = ['fixed-monthly', 'fixed-annual', 'per-use', 'free', 'one-time'];
export const VENDOR_STATUSES = ['active', 'trial', 'planned', 'paused', 'cancelling', 'cancelled'];
export const MAX_PROJECTS = 50;

export const BILLING_LABELS: Record<string, string> = {
  'fixed-monthly': 'a month',
  'fixed-annual': 'a year',
  'per-use': 'per use (a typical month)',
  free: 'free',
  'one-time': 'once',
};

export const MONEY_LABELS: Record<MoneyStatus, string> = {
  unknown: 'Values missing',
  nothing: 'Costs nothing',
  'no-income': 'Costs, no income yet',
  covered: 'Pays for itself',
  short: 'Costs more than it earns',
};

export const MONEY_TONES: Record<MoneyStatus, 'ok' | 'warning' | 'error' | 'muted'> = {
  unknown: 'warning',
  nothing: 'muted',
  'no-income': 'muted',
  covered: 'ok',
  short: 'error',
};

export function projectLabel(project: LedgerProject | null): string {
  if (!project) return 'shared';
  return project.key || project.apex_id;
}

// A window's figure as a month, the way the API works out total and net: 30 days' worth
export const MONTH_DAYS = 30;
export function perMonth(value: number, days: number): number {
  return days > 0 ? (value * MONTH_DAYS) / days : value;
}

// A monthly figure, or "unknown" where nobody has entered one
export function monthlyText(value: number | null): string {
  return value === null ? 'unknown' : usd(value);
}

// What a vendor costs, as entered: "$12.00 a year", "free", "unknown"
export function priceText(v: Pick<LedgerVendor, 'billing' | 'amount_usd'>): string {
  if (v.billing === 'free') return 'free';
  if (v.billing === null) return v.amount_usd === null ? 'unknown' : `${usd(v.amount_usd)}, billing unknown`;
  if (v.amount_usd === null) return `unknown, ${BILLING_LABELS[v.billing] ?? v.billing}`;
  return `${usd(v.amount_usd)} ${BILLING_LABELS[v.billing] ?? v.billing}`;
}

export function renewalText(days: number): string {
  if (days === 0) return 'today';
  if (days === 1) return 'tomorrow';
  if (days > 1) return `in ${days} days`;
  if (days === -1) return 'yesterday (passed)';
  return `${-days} days ago (passed)`;
}

// Who uses a vendor, as the table shows it: "DCL 50%, GGD 50%, RES planned"
export function usedByText(v: LedgerVendor): string {
  const parts = v.projects.map(u => {
    const label = projectLabel(u.project);
    return u.status === 'planned' ? `${label} planned` : `${label} ${round(u.share_pct)}%`;
  });
  if (v.shared_pct > 0 && v.projects.some(u => u.status !== 'planned')) parts.push(`shared ${round(v.shared_pct)}%`);
  return parts.join(', ') || 'shared';
}

function round(n: number): string {
  return Number.isInteger(n) ? String(n) : n.toFixed(1);
}

// One project's use of a vendor, as the form reads and writes it
export type Use = {
  key: string;
  share_pct: number | null; // null: an even split
  status: 'in-use' | 'planned';
};

// "GGD, DCL 60%, VLF planned" as uses, or the first problem with it
export function parseUses(text: string): { uses: Use[] } | { error: string } {
  const uses: Use[] = [];
  for (const part of text.split(',').map(p => p.trim()).filter(Boolean)) {
    const words = part.split(/\s+/);
    const key = words[0].toUpperCase();
    if (!/^[A-Z]{2,5}$/.test(key)) return { error: `Not a project key: ${words[0]}` };
    if (uses.some(u => u.key === key)) return { error: `${key} is named twice.` };
    const use: Use = { key, share_pct: null, status: 'in-use' };
    for (const word of words.slice(1)) {
      const share = word.match(/^(\d+(?:\.\d+)?)%$/);
      if (share) {
        const pct = Number(share[1]);
        if (pct > 100) return { error: `${key}: a share is at most 100%.` };
        use.share_pct = pct;
      } else if (word.toLowerCase() === 'planned') {
        use.status = 'planned';
      } else {
        return { error: `${key}: "${word}" is not a share (like 60%) or "planned".` };
      }
    }
    uses.push(use);
  }
  if (uses.length > MAX_PROJECTS) return { error: `At most ${MAX_PROJECTS} projects.` };
  return { uses };
}

export function usesText(uses: Use[]): string {
  return uses.map(u => [u.key, u.share_pct === null ? '' : `${u.share_pct}%`, u.status === 'planned' ? 'planned' : '']
    .filter(Boolean).join(' ')).join(', ');
}

// A vendor's uses as entered (not the split worked out from them), read from the projects'
// dependency lists: only live projects with a key can be named in the form
export function vendorUses(data: Ledger, vendorId: string): (Use & { purpose: string | null; criticality: string })[] {
  const found = [];
  for (const p of data.projects) {
    for (const d of p.dependencies) {
      if (d.vendor_id !== vendorId || !p.project.key) continue;
      found.push({
        key: p.project.key, share_pct: d.share_pct_set,
        status: d.status === 'planned' ? 'planned' as const : 'in-use' as const,
        purpose: d.purpose, criticality: d.criticality,
      });
    }
  }
  return found.sort((a, b) => a.key.localeCompare(b.key));
}

export type VendorForm = {
  name: string;
  category: string;
  plan: string;
  billing: string; // '' when unknown
  amount_usd: string; // '' when unknown
  renews_on: string; // '' or YYYY-MM-DD
  status: string;
  notes: string;
  uses: string; // "GGD, DCL 60%"
};

export function emptyVendorForm(): VendorForm {
  return { name: '', category: 'other', plan: '', billing: '', amount_usd: '', renews_on: '',
    status: 'active', notes: '', uses: '' };
}

export function vendorFormOf(v: LedgerVendor, data: Ledger): VendorForm {
  return {
    name: v.name, category: v.category, plan: v.plan ?? '', billing: v.billing ?? '',
    amount_usd: v.amount_usd === null ? '' : String(v.amount_usd), renews_on: v.renews_on ?? '',
    status: v.status, notes: v.notes ?? '', uses: usesText(vendorUses(data, v.id)),
  };
}

export type VendorBody = {
  name: string;
  category: string;
  plan: string | null;
  billing: string | null;
  amount_usd: number | null;
  renews_on: string | null;
  status: string;
  notes: string | null;
};

// The vendor's fields and its uses from the form, or the first problem with them. The API
// checks the same and more; this only spares a round trip for plain mistakes
export function vendorBodyOf(form: VendorForm): { body: VendorBody; uses: Use[] } | { error: string } {
  const name = form.name.trim();
  if (!name) return { error: 'Give it a name.' };
  if (name.length > 100) return { error: 'Keep the name to 100 characters.' };
  if (!CATEGORIES.includes(form.category)) return { error: 'Pick what it does.' };
  if (form.billing && !BILLING.includes(form.billing)) return { error: 'Pick how it bills.' };
  if (!VENDOR_STATUSES.includes(form.status)) return { error: 'Pick where it stands.' };
  let amount: number | null = null;
  const typed = form.amount_usd.trim().replace(/^\$/, '').replace(/,/g, '');
  if (typed) {
    amount = Number(typed);
    if (!Number.isFinite(amount) || amount < 0) return { error: 'The amount is a number of dollars, 0 or more.' };
    amount = Math.round(amount * 100) / 100;
  }
  const renews = form.renews_on.trim();
  if (renews && !/^\d{4}-\d{2}-\d{2}$/.test(renews)) return { error: 'The renewal is a date.' };
  if (form.plan.trim().length > 100) return { error: 'Keep the plan to 100 characters.' };
  const parsed = parseUses(form.uses);
  if ('error' in parsed) return parsed;
  return {
    body: {
      name, category: form.category, plan: form.plan.trim() || null, billing: form.billing || null,
      amount_usd: amount, renews_on: renews || null, status: form.status,
      notes: form.notes.trim() || null,
    },
    uses: parsed.uses,
  };
}

export type UseChange =
  | { action: 'put'; key: string; body: { purpose: string | null; criticality: string; status: string; share_pct: number | null } }
  | { action: 'remove'; key: string };

// What saving an edit does to the vendor's uses: projects added or changed are set (keeping
// the purpose and criticality they had), projects taken out are removed. Unchanged ones are
// left alone
export function diffUses(before: (Use & { purpose: string | null; criticality: string })[], after: Use[]): UseChange[] {
  const changes: UseChange[] = [];
  for (const use of after) {
    const old = before.find(b => b.key === use.key);
    if (old && old.share_pct === use.share_pct && old.status === use.status) continue;
    changes.push({ action: 'put', key: use.key, body: {
      purpose: old?.purpose ?? null, criticality: old?.criticality ?? 'important',
      status: use.status, share_pct: use.share_pct,
    } });
  }
  for (const old of before) {
    if (!after.some(u => u.key === old.key)) changes.push({ action: 'remove', key: old.key });
  }
  return changes;
}

// A removal the API answers 404 for because the project no longer uses the vendor (another
// window took it off first) is done already; a 404 for the vendor itself is not
export const VENDOR_GONE = 'Vendor not found';
export function removedAlready(change: UseChange, status: number | null, detail: string | null): boolean {
  return change.action === 'remove' && status === 404 && detail !== null && detail !== VENDOR_GONE;
}

export function vendorPath(id?: string, key?: string): string {
  const base = id ? `/api/ledger/vendors/${encodeURIComponent(id)}` : '/api/ledger/vendors';
  return key ? `${base}/projects/${encodeURIComponent(key)}` : base;
}

// Where "Use Ledger's figure" saves for a gap that says a project's docs and Ledger differ about
// a vendor's cost; null for every other gap
export function docsFixPath(data: Ledger, gap: LedgerGap): string | null {
  const project = gap.project;
  if (gap.field !== 'docs' || !gap.vendor_id || !project?.key) return null;
  const row = data.projects.find(p => p.project.id === project.id);
  const differs = row?.dependencies.some(d => d.vendor_id === gap.vendor_id && d.docs_differ);
  return differs ? `${vendorPath(gap.vendor_id, project.key)}/docs` : null;
}

// A save error after some of the edit's calls went through says so: the list below is then
// what is saved, and the form still holds the rest
export function partlySaved(message: string, landed: number): string {
  if (landed <= 0) return message;
  return `${message} The other changes before it were saved; the list shows what is there now.`;
}

export function saveError(status: number | null, detail: string | null): string {
  if (status === 404) return 'That vendor is no longer there; the list has been refreshed.';
  if (status === 409) return detail ?? 'A vendor with that name exists.';
  if (status === 422 && detail) return detail;
  return 'Could not save the vendor.';
}
