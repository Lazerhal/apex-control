// Tests for lib/credit-watchdog.ts: the model budgets on the Costs page.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/credit-watchdog.ts', import.meta.url));
const nodeRequire = createRequire(modulePath);
const ts = nodeRequire('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(nodeRequire, compiled, compiled.exports);
const lib = compiled.exports;

const python = path => readFileSync(fileURLToPath(new URL(`../../${path}`, import.meta.url)), 'utf8');
const usd = n => `$${n.toFixed(2)}`;
const model = (extra = {}) => ({
  model: 'claude-sonnet-4-6', provider: 'anthropic', source: 'api-key', usd: 8, runs: 3,
  unpriced: 0, tokens: null, routes: [], ...extra,
});

describe('the budget', () => {
  test('is red once spent, amber from the first threshold, green under it', () => {
    assert.equal(lib.budgetTone({ level: 100, budget_usd: 5 }), 'error');
    assert.equal(lib.budgetTone({ level: 80, budget_usd: 5 }), 'warning');
    assert.equal(lib.budgetTone({ level: 50, budget_usd: 5 }), 'warning');
    assert.equal(lib.budgetTone({ level: null, budget_usd: 5 }), 'ok');
    assert.equal(lib.budgetTone({ level: null, budget_usd: 0 }), 'muted');
  });

  test('its bar stays inside, and any spend shows', () => {
    assert.equal(lib.barWidth({ percent: 240, paid_usd: 12 }), 100);
    assert.equal(lib.barWidth({ percent: 0, paid_usd: 0.01 }), 1);
    assert.equal(lib.barWidth({ percent: 0, paid_usd: 0 }), 0);
    assert.equal(lib.barWidth({ percent: null, paid_usd: 4 }), 0);
  });

  test('in words', () => {
    assert.equal(lib.budgetText({ percent: 81, budget_usd: 10 }, usd), '81% of $10.00');
    assert.equal(lib.budgetText({ percent: null, budget_usd: 0 }, usd), 'not watched');
  });
});

describe('cheaper models', () => {
  const route = { model: 'claude-haiku-5-5', saves_usd: 7.65, saves_pct: 95.7, note: null };

  test('say what they save, and their condition', () => {
    assert.deepEqual(
      lib.routeTexts(model({ routes: [route, { ...route, note: 'for prompts up to 100,000 tokens' }] }), usd),
      ['claude-haiku-5-5: 96% less ($7.65)',
        'claude-haiku-5-5: 96% less ($7.65), for prompts up to 100,000 tokens']);
    assert.deepEqual(lib.routeTexts(model(), usd), []);
  });

  test('on a plan no dollars are saved', () => {
    assert.deepEqual(lib.routeTexts(model({ source: 'plan', routes: [route] }), usd),
      ['claude-haiku-5-5: 96% less']);
  });
});

describe('the note', () => {
  test('says when it speaks up, lowest threshold first', () => {
    assert.equal(lib.watchdogNote({ on: true, levels: [100, 80, 50], tell_from: 80 }),
      'Findings at 50, 80 and 100% of a budget and each time it doubles after that; Austin says so in Telegram from 80%.');
    assert.match(lib.watchdogNote({ on: false, levels: [100], tell_from: 80 }), /off \(CREDIT_WATCHDOG\)/);
  });
});

test('rows have a key each, the shared calls too', () => {
  assert.equal(lib.rowKey({ project: { id: 'p1' } }), 'p1');
  assert.equal(lib.rowKey({ project: null }), 'shared');
});

test('gives the logs and the runs of one model a key each', () => {
  const plan = { source: 'plan' };
  assert.notEqual(lib.modelKey(model({ ...plan, tokens: 0 })), lib.modelKey(model(plan)));
  assert.notEqual(lib.modelKey(model(plan)), lib.modelKey(model()));
});

test('knows every place spend comes from', () => {
  const kinds = python('api/credit_watchdog_schemas.py').match(/source: Literal\[([^\]]+)\]/)[1];
  assert.deepEqual(Object.keys(lib.SOURCE_LABELS).sort(),
    [...kinds.matchAll(/"([^"]+)"/g)].map(m => m[1]).sort());
});
