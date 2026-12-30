// Tests for lib/costs.ts: the Costs page's amounts, filters, sorting and model spend split.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/costs.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const costs = compiled.exports;

const proj = (key, extra = {}) => ({ id: `id-${key}`, apex_id: `APEX-${key}`, key, name: key.toLowerCase(), deleted: false, ...extra });

const noIncome = () => ({
  sales_usd: 0, refunds_usd: 0, fees_usd: 0, net_usd: 0, sales: 0, other_currency: 0, partly_refunded: 0,
});

const row = (key, extra = {}) => ({
  project: proj(key),
  stage: 'live',
  monthly_cost_usd: 0,
  monthly_revenue_usd: 0,
  income: noIncome(),
  cost_efficiency_flag: 'healthy',
  items_monthly_usd: 0,
  per_use_items: 0,
  model_paid_usd: 0,
  model_plan_usd: 0,
  ...extra,
});

const item = (name, kind, key = 'APX', extra = {}) => ({
  id: `item-${name}`, project: proj(key), name, type: 'fixed-monthly', kind,
  amount_usd: 1, monthly_usd: 1, billing_date: null, notes: null, ...extra,
});

const run = (model, extra = {}) => ({
  project: proj('APX'), provider: 'openrouter', model, on_plan: false,
  runs: 1, failed: 0, unpriced: 0, cost_usd: 0, ...extra,
});

// The API's own kinds, read from src/api/routers/costs.py, so the page cannot drift from them
const router = readFileSync(fileURLToPath(new URL('../../api/routers/costs.py', import.meta.url)), 'utf8');

describe('kinds', () => {
  test('knows every kind the API sends, and other', () => {
    const block = router.match(/^ITEM_KINDS = \{([\s\S]*?)^\}/m);
    assert.ok(block, 'ITEM_KINDS not found in src/api/routers/costs.py');
    const apiKinds = new Set([...block[1].matchAll(/\("([^"]+)",/g)].map(m => m[1]));
    apiKinds.add('other');
    assert.deepEqual([...costs.KIND_ORDER].sort(), [...apiKinds].sort());
    for (const k of costs.KIND_ORDER) assert.ok(costs.KIND_LABELS[k]);
  });
  test('counts items by kind', () => {
    const counts = costs.countKinds([item('a', 'recurring'), item('b', 'recurring'), item('c', 'free'), item('d', 'weird')]);
    assert.deepEqual(counts, { recurring: 2, 'per-use': 0, 'one-time': 0, free: 1, other: 1 });
  });
});

describe('usd', () => {
  test('shows cents and thousands', () => {
    assert.equal(costs.usd(0), '$0.00');
    assert.equal(costs.usd(12.5), '$12.50');
    assert.equal(costs.usd(1234.567), '$1,234.57');
    assert.equal(costs.usd(-3), '-$3.00');
  });
  test('never shows a cheap call as zero', () => {
    assert.equal(costs.usd(0.0042), '$0.0042');
    assert.equal(costs.usd(0.004), '$0.004');
    assert.equal(costs.usd(0.00000001), '<$0.0001');
  });
  test('shows a dash for no amount', () => {
    assert.equal(costs.usd(null), '—');
    assert.equal(costs.usd(undefined), '—');
    assert.equal(costs.usd(NaN), '—');
  });
});

describe('filterItems', () => {
  const items = [item('a', 'recurring'), item('b', 'per-use'), item('c', 'recurring', 'GGD')];
  test('by kind and project', () => {
    assert.deepEqual(costs.filterItems(items, { kind: 'recurring' }).map(i => i.name), ['a', 'c']);
    assert.deepEqual(costs.filterItems(items, { project: 'GGD' }).map(i => i.name), ['c']);
    assert.deepEqual(costs.filterItems(items, { kind: 'recurring', project: 'APX' }).map(i => i.name), ['a']);
    assert.equal(costs.filterItems(items, { kind: 'all', project: 'all' }).length, 3);
  });
});

describe('projects', () => {
  test('label is the key, else the APEX id; no project is shared', () => {
    assert.equal(costs.projectLabel(proj('APX')), 'APX');
    assert.equal(costs.projectLabel(proj('X', { key: null })), 'APEX-X');
    assert.equal(costs.projectLabel(null), 'shared');
  });
  test('known monthly cost is the larger of the estimate and the items', () => {
    assert.equal(costs.monthlyKnown({ monthly_cost_usd: 40, items_monthly_usd: 22 }), 40);
    assert.equal(costs.monthlyKnown({ monthly_cost_usd: 0, items_monthly_usd: 22 }), 22);
  });
  test('costliest first, then by name', () => {
    const rows = [row('ZZZ'), row('BBB', { monthly_cost_usd: 5 }), row('AAA'), row('CCC', { model_paid_usd: 9 })];
    assert.deepEqual(costs.sortProjects(rows).map(r => r.project.key), ['CCC', 'BBB', 'AAA', 'ZZZ']);
  });
  test('a project with nothing recorded is dimmed', () => {
    assert.equal(costs.hasNoCosts(row('A')), true);
    assert.equal(costs.hasNoCosts(row('A', { per_use_items: 1 })), false);
    assert.equal(costs.hasNoCosts(row('A', { model_plan_usd: 0.5 })), false);
    assert.equal(costs.hasNoCosts(row('A', { model_paid_incomplete: true })), false);
    assert.equal(costs.hasNoCosts(row('A', { income: { ...noIncome(), sales: 1, sales_usd: 5, net_usd: 4.5 } })), false);
  });
  test('offers each project once, in order', () => {
    assert.deepEqual(costs.projectOptions([row('GGD'), row('APX'), row('GGD')]), ['APX', 'GGD']);
  });
});

describe('model spend', () => {
  test('splits paid from runs on a plan, costliest first', () => {
    const { paid, plan } = costs.splitModels([
      run('a', { cost_usd: 1 }), run('b', { cost_usd: 3 }), run('claude', { on_plan: true, cost_usd: 9 }),
    ]);
    assert.deepEqual(paid.map(m => m.model), ['b', 'a']);
    assert.deepEqual(plan.map(m => m.model), ['claude']);
  });
  test('runs without a project are the shared ones', () => {
    const shared = costs.sharedModels([run('a'), run('b', { project: null }),
      run('c', { project: null, on_plan: true })]);
    assert.deepEqual(shared.map(m => m.model), ['b']);  // a run on a plan is no shared cost
  });
  test('says how runs went', () => {
    assert.equal(costs.runsLabel({ runs: 1, failed: 0, unpriced: 0 }), '1 run');
    assert.equal(costs.runsLabel({ runs: 12, failed: 1, unpriced: 2 }), '12 runs, 1 failed, 2 with no cost reported');
  });
});

describe('income', () => {
  test('anything that came in or went back counts, in any currency', () => {
    assert.equal(costs.hasIncome(noIncome()), false);
    assert.equal(costs.hasIncome(null), false);
    assert.equal(costs.hasIncome({ ...noIncome(), refunds_usd: -3, net_usd: -3 }), true);
    assert.equal(costs.hasIncome({ ...noIncome(), other_currency: 2 }), true);
  });
  test('a dollar figure shows only for income in dollars', () => {
    assert.equal(costs.hasUsdIncome({ ...noIncome(), other_currency: 2 }), false);
    assert.equal(costs.hasUsdIncome({ ...noIncome(), fees_usd: 0.3 }), true);
    assert.equal(costs.hasUsdIncome(null), false);
  });
  test('net is green only for money made, red for a loss', () => {
    assert.equal(costs.netColor(12.5), 'var(--success)');
    assert.equal(costs.netColor(-12.5), '#EF4444');
    assert.equal(costs.netColor(0), undefined);
    assert.equal(costs.netColor(null), undefined);
  });
  test('notes sales, refunds and what was not added in', () => {
    assert.equal(costs.incomeNote(noIncome()), '');
    assert.equal(costs.incomeNote({ ...noIncome(), sales: 1 }), '1 sale');
    assert.equal(costs.incomeNote({ ...noIncome(), sales: 3, refunds_usd: -5, partly_refunded: 1, other_currency: 2 }),
      '3 sales · refunds and disputes -$5.00 · 1 partly refunded · 2 in another currency');
    // A reversal can leave the figure above zero: it reads as signed, never as "refunded"
    assert.equal(costs.incomeNote({ ...noIncome(), refunds_usd: 10 }), 'refunds and disputes $10.00');
  });
});

describe('income sources', () => {
  const now = Date.parse('2026-12-23T10:00:00Z');
  const src = (extra = {}) => ({
    source: 'stripe', account: 'DCL', name: 'Stripe (DCL)', configured: true,
    last_run_at: '2026-12-23T08:00:00Z', last_ok_at: '2026-12-23T08:00:00Z', error: null, last_read: 4, ...extra,
  });
  test('read, with its record count', () => {
    assert.deepEqual(costs.sourceState(src(), now), { label: 'read 2 h ago, 4 records', tone: 'ok' });
    assert.deepEqual(costs.sourceState(src({ last_read: 1 }), now), { label: 'read 2 h ago, 1 record', tone: 'ok' });
  });
  test('a read that left something out says so', () => {
    const state = costs.sourceState(src({ error: 'Read, but 1 row was not readable and not saved' }), now);
    assert.equal(state.tone, 'warning');
    assert.match(state.label, /^read 2 h ago, 4 records\. Read, but 1 row/);
  });
  test('a failed last read is an error, even after a good one', () => {
    const state = costs.sourceState(src({ last_run_at: '2026-12-23T09:30:00Z', error: 'Stripe (DCL) refused the key (401)' }), now);
    assert.deepEqual(state, { label: 'last read failed (30 min ago): Stripe (DCL) refused the key (401)', tone: 'error' });
    assert.equal(costs.sourceState(src({ last_ok_at: null, error: 'x' }), now).tone, 'error');
  });
  test('not read yet, and a key taken out', () => {
    assert.equal(costs.sourceState(src({ last_run_at: null, last_ok_at: null, last_read: null }), now).tone, 'muted');
    assert.deepEqual(costs.sourceState(src({ configured: false }), now), { label: 'key taken out; last read 2 h ago', tone: 'muted' });
  });
  test('ago', () => {
    assert.equal(costs.ago(null, now), 'never');
    assert.equal(costs.ago('2026-12-23T09:59:40Z', now), 'just now');
    assert.equal(costs.ago('2026-12-20T10:00:00Z', now), '3 d ago');
  });
});

describe('incompleteNote', () => {
  test('names the projects whose model spend is not all read', () => {
    assert.equal(costs.incompleteNote([row('APX', { model_paid_incomplete: false })]), null);
    const note = costs.incompleteNote([row('GGD', { model_paid_incomplete: true }),
      row('DCL', { model_paid_incomplete: true }), row('APX', { model_paid_incomplete: false })]);
    assert.match(note, /^Not all read yet for DCL, GGD:/);
  });
});

describe('itemPrice and costsQuery', () => {
  test('reads each type plainly', () => {
    assert.equal(costs.itemPrice({ type: 'fixed-monthly', kind: 'recurring', amount_usd: 20, monthly_usd: 20 }), '$20.00 a month');
    assert.equal(costs.itemPrice({ type: 'fixed-annual', kind: 'recurring', amount_usd: 12, monthly_usd: 1 }), '$12.00 a year ($1.00 a month)');
    assert.equal(costs.itemPrice({ type: 'per-use', kind: 'per-use', amount_usd: 3, monthly_usd: null }), '$3.00 per use');
    assert.equal(costs.itemPrice({ type: 'free', kind: 'free', amount_usd: 0, monthly_usd: 0 }), 'free');
    assert.equal(costs.itemPrice({ type: 'one-time', kind: 'one-time', amount_usd: 50, monthly_usd: null }), '$50.00 once');
    assert.equal(costs.itemPrice({ type: 'barter', kind: 'other', amount_usd: 7, monthly_usd: null }), '$7.00 (barter)');
  });
  test('builds the query', () => {
    assert.equal(costs.costsQuery({}), '');
    assert.equal(costs.costsQuery({ days: 30 }), '?days=30');
  });
  test('offers windows the API accepts', () => {
    for (const w of costs.WINDOWS) assert.ok(Number.isInteger(w) && w >= 1 && w <= 365);
  });
});
