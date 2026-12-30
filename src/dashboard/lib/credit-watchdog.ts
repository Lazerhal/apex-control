// The credit watchdog on the Costs page: what each project spends on each model, against its
// budget, and the cheaper models to try (GET /api/costs/watchdog,
// src/api/routers/credit_watchdog.py). Pure helpers, tested in tests/credit-watchdog.test.mjs.
import type { CostProject } from './costs';

export type CheaperRoute = {
  model: string;
  saves_usd: number; // a month, if it took all of the work; on a plan, at list price
  saves_pct: number;
  note: string | null;
};

export type WatchedModel = {
  model: string;
  provider: string;
  source: 'api-key' | 'apex' | 'plan';
  usd: number | null; // null: a model with no known price
  runs: number;
  unpriced: number;
  tokens: number | null;
  routes: CheaperRoute[];
};

export type WatchedProject = {
  project: CostProject | null; // null: calls of no live project
  paid_usd: number;
  budget_usd: number; // a month; 0: not watched
  percent: number | null;
  level: number | null; // the highest threshold reached
  incomplete: boolean;
  plan_usd: number; // at list price: nothing extra was paid
  plan_budget_usd: number;
  over_plan_budget: boolean;
  suggestion: string | null;
  models: WatchedModel[];
};

export type CreditWatchdog = {
  days: number;
  since: string;
  on: boolean;
  levels: number[];
  tell_from: number;
  prices_read: string;
  prices_url: string;
  projects: WatchedProject[];
};

export const SOURCE_LABELS: Record<WatchedModel['source'], string> = {
  'api-key': 'own API key',
  apex: 'APEX’s calls',
  plan: 'on a plan',
};

export type Tone = 'ok' | 'warning' | 'error' | 'muted';

// How full a budget is, by its thresholds: red once it is spent, amber from the first one on
export function budgetTone(row: Pick<WatchedProject, 'level' | 'budget_usd'>): Tone {
  if (row.budget_usd <= 0) return 'muted';
  if (row.level === null) return 'ok';
  return row.level >= 100 ? 'error' : 'warning';
}

// How much of the bar to fill: never past its end, and a sliver for any spend at all
export function barWidth(row: Pick<WatchedProject, 'percent' | 'paid_usd'>): number {
  if (row.percent === null || row.paid_usd <= 0) return 0;
  return Math.min(100, Math.max(1, row.percent));
}

// "81% of $10.00", "not watched"
export function budgetText(row: Pick<WatchedProject, 'percent' | 'budget_usd'>, usd: (n: number) => string): string {
  return row.percent === null ? 'not watched' : `${row.percent}% of ${usd(row.budget_usd)}`;
}

// The cheaper models for one line, one text each: "claude-sonnet-5-6: 50% less ($4.10)"
export function routeTexts(model: WatchedModel, usd: (n: number) => string): string[] {
  return model.routes.map(r => {
    const note = r.note ? `, ${r.note}` : '';
    // On a plan nothing is paid, so no dollars are saved: only its limits last longer
    const saved = model.source === 'plan' ? '' : ` (${usd(r.saves_usd)})`;
    return `${r.model}: ${Math.round(r.saves_pct)}% less${saved}${note}`;
  });
}

// What the watchdog does with these figures, for the section's note
export function watchdogNote(data: Pick<CreditWatchdog, 'on' | 'levels' | 'tell_from'>): string {
  if (!data.on) return 'The watchdog is off (CREDIT_WATCHDOG): no findings or messages are made.';
  const levels = [...data.levels].sort((a, b) => a - b);
  const list = levels.length > 1
    ? `${levels.slice(0, -1).join(', ')} and ${levels[levels.length - 1]}`
    : String(levels[0] ?? '');
  return `Findings at ${list}% of a budget and each time it doubles after that; Austin says so in Telegram from ${data.tell_from}%.`;
}

// A model's key in its project. The same one can have two rows on a plan: what the session logs
// hold, and the worker's runs they don't
export function modelKey(model: Pick<WatchedModel, 'provider' | 'model' | 'source' | 'tokens'>): string {
  return [model.provider, model.model, model.source, model.tokens === null ? 'runs' : 'logs'].join('/');
}

// A row's key: the shared calls have no project
export function rowKey(row: Pick<WatchedProject, 'project'>): string {
  return row.project?.id ?? 'shared';
}
