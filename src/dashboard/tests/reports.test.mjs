// Tests for lib/reports.ts: the Reports page's headline, counts and formatting.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/reports.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const reports = compiled.exports;

const APX = { id: 'p1', apex_id: 'SAAS-001', key: 'APX', name: 'APEX' };

const empty = () => ({
  period: 'day', since: '2026-12-23T00:00:00Z', until: '2026-12-24T00:00:00Z',
  shipped: { tasks_done: [], tasks_done_count: 0, forge_merged: [], forge_merged_count: 0, commits_7d: null, commits_7d_capped: false },
  stuck: { blocked_tasks: [], blocked_count: 0, forge_failed: [], forge_failed_count: 0, approvals_pending: 0,
    oldest_pending_approval_at: null, stale_prs: [], stale_pr_count: 0, stale_prs_partial: false, ci_failing: [] },
  next_up: [],
  money: { model_cost_usd: 0, model_plan_usd: 0, model_calls: 0, model_failures: 0, spend_by_project: [], income: [],
    monthly_cost_usd: 0, monthly_revenue_usd: 0 },
  activity: { events: 0, errors: 0, by_module: {} },
  intake: { ideas: 0, findings: 0, scout_reports: 0, approvals_requested: 0 },
  machine: { alerts_started: 0, critical_alerts: 0, open_alerts: 0 },
  projects: [],
});

const schemas = readFileSync(fileURLToPath(new URL('../../api/schemas.py', import.meta.url)), 'utf8');
const pyTuple = (name) => [...schemas.match(new RegExp(`^${name}\\s*=\\s*\\(([^)]*)\\)`, 'm'))[1]
  .matchAll(/"([^"]+)"/g)].map(m => m[1]);

describe('matches the API', () => {
  test('periods and health levels are those in src/api/schemas.py', () => {
    assert.deepEqual([...reports.PERIODS], pyTuple('REPORT_PERIODS'));
    assert.deepEqual([...reports.HEALTH_LEVELS], pyTuple('HEALTH_LEVELS'));
  });

  test('the list cap is the one in src/api/routers/reports.py', () => {
    const py = readFileSync(fileURLToPath(new URL('../../api/routers/reports.py', import.meta.url)), 'utf8');
    assert.match(py, new RegExp(`^LIST_LIMIT = ${reports.LIST_LIMIT}$`, 'm'));
  });
});

describe('headline', () => {
  test('a quiet day', () => {
    assert.equal(reports.headline(empty()), 'In the last day: 0 tasks done, nothing stuck.');
    const partial = empty();
    partial.stuck.stale_prs_partial = true;
    assert.equal(reports.headline(partial), 'In the last day: 0 tasks done, nothing stuck found (idle PRs may be missing).');
  });

  test('a busy week', () => {
    const r = empty();
    r.period = 'week';
    r.shipped.tasks_done_count = 1;
    r.shipped.forge_merged = [{ id: 'c' }]; // the list is capped; the count is not
    r.shipped.forge_merged_count = 2;
    r.stuck.blocked_tasks = [{ id: 't' }];
    r.stuck.blocked_count = 1; // whole counts, not the capped lists
    r.stuck.approvals_pending = 3; // counts as one thing
    r.projects = [{ health: 'attention' }, { health: 'good' }];
    assert.equal(reports.headline(r),
      'In the last week: 1 task done, 2 Forge changes merged, 2 things stuck, 1 project needs attention.');
    assert.equal(reports.stuckCount(r), 2);
    r.stuck.blocked_count = 25; // past the list's cap
    assert.equal(reports.stuckCount(r), 26);
    assert.deepEqual(reports.countHealth(r.projects), { good: 1, watch: 0, attention: 1 });
  });
});

describe('the weekly review', () => {
  const review = {
    since: '2026-12-28T13:15:00Z', until: '2027-01-04T13:15:00Z', written_at: '2027-01-04T13:16:00Z',
    model: 'qwen3:14b', note: null,
  };
  const now = Date.parse('2027-01-04T15:16:00Z');

  test('its days, in the viewer\'s time zone', () => {
    assert.equal(reports.reviewSpan(review, 'America/Chicago'), 'Dec 28 – Jan 4');
    const late = { since: '2026-12-28T02:00:00Z', until: '2027-01-04T02:00:00Z' };
    assert.equal(reports.reviewSpan(late, 'America/Chicago'), 'Dec 27 – Jan 3');
    assert.equal(reports.reviewDays(review), 7);
    assert.equal(reports.reviewDays({ ...review, since: '2026-12-21T13:20:00Z' }), 14); // a Monday without one
  });

  test('whose words it is in', () => {
    assert.match(reports.reviewSource(review, now), /^Written 2 h ago by the local model \(qwen3:14b\), which can be wrong: .* with nothing under it is a plain fact\.$/);
    assert.equal(reports.reviewSource({ ...review, model: null, note: 'The local model gave no answer: local timed out' }, now),
      'Written 2 h ago, in plain facts only. The local model gave no answer: local timed out.');
    assert.equal(reports.reviewSource({ ...review, model: null }, now), 'Written 2 h ago, in plain facts only.');
  });

  test('its numbers', () => {
    assert.equal(reports.numberText(12, 'count'), '12');
    assert.equal(reports.numberText(1.5, 'usd'), '$1.50');
  });

  test('no more weeks are asked for than the API gives, and the types have its fields', () => {
    const weekly = readFileSync(fileURLToPath(new URL('../../api/routers/weekly.py', import.meta.url)), 'utf8');
    assert.ok(reports.REVIEWS_SHOWN <= Number(weekly.match(/^MAX_REVIEWS = (\d+)$/m)[1]));
    const python = readFileSync(fileURLToPath(new URL('../../weekly_review.py', import.meta.url)), 'utf8');
    const lib = readFileSync(modulePath, 'utf8').match(/export type WeeklyReview = \{([\s\S]*?)\n\};/)[1];
    const fields = [...python.matchAll(/^class (?:WeeklyReview|StoredReview)\(.*\):\n((?: {4}.*\n)+)/gm)]
      .flatMap(m => [...m[1].matchAll(/^ {4}(\w+):/gm)].map(f => f[1]));
    assert.ok(fields.length > 10);
    for (const field of fields.filter(f => f !== 'message')) { // Austin's text, not used by the page
      assert.match(lib, new RegExp(`^  ${field}:`, 'm'), field);
    }
  });
});

describe('formatting', () => {
  test('dollars and income', () => {
    assert.equal(reports.usd(12.5), '$12.50');
    assert.equal(reports.usd(0.0123), '$0.0123');
    assert.equal(reports.usd(0), '$0.00');
    assert.equal(reports.usd(-3), '-$3.00');
    assert.equal(reports.usd(NaN), '$0');
    assert.equal(reports.money(91100, 'usd'), '911.00 USD');
    assert.equal(reports.money(500, 'jpy'), '500 JPY');
    assert.equal(reports.money(500, 'XOF'), '500 XOF');
    assert.equal(reports.money(500, 'isk'), '5.00 ISK'); // two decimals, as the ledger has it
  });

  test('spend not in the listed rows', () => {
    const m = { model_cost_usd: 10, spend_by_project: [{ project: APX, cost_usd: 4, calls: 1 }] };
    assert.equal(reports.otherSpend(m), 6); // a deleted project's 6 dollars
    assert.equal(reports.otherSpend({ ...m, model_cost_usd: 4 }), 0);
    const many = Array.from({ length: 8 }, () => ({ project: APX, cost_usd: 1, calls: 1 }));
    assert.equal(reports.otherSpend({ model_cost_usd: 8, spend_by_project: many }), 2);
  });

  test('zero-decimal currencies match the ledger', () => {
    const rules = readFileSync(fileURLToPath(new URL('../../ledger/rules.py', import.meta.url)), 'utf8');
    const block = rules.match(/ZERO_DECIMAL = frozenset\(\{([^}]*)\}\)/);
    assert.ok(block, 'ZERO_DECIMAL not found in src/ledger/rules.py');
    const ledger = [...block[1].matchAll(/"([a-z]{3})"/g)].map(m => m[1]).sort();
    assert.deepEqual([...reports.ZERO_DECIMAL].sort(), ledger);
  });

  test('labels, times and links', () => {
    assert.equal(reports.projectLabel(APX), 'APX');
    assert.equal(reports.projectLabel(null), 'no project');
    const now = Date.parse('2026-12-24T12:00:00Z');
    assert.equal(reports.ago(null, now), 'never');
    assert.equal(reports.ago('2026-12-24T11:30:00Z', now), '30 min ago');
    assert.equal(reports.ago('2026-12-21T12:00:00Z', now), '3 d ago');
    assert.equal(reports.safeLink('https://github.com/o/r/pull/1'), 'https://github.com/o/r/pull/1');
    assert.equal(reports.safeLink('javascript:alert(1)'), null);
    assert.equal(reports.safeLink('not a url'), null);
    assert.equal(reports.safeLink(null), null);
  });
});
