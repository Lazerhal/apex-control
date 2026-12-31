// Tests for lib/purchases.ts: the Costs page's "Bought once" form, time spans and texts.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/purchases.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const purchases = compiled.exports;

const GGD = { id: 'p1', apex_id: 'CONT-001', key: 'GGD', name: 'GearGame Daily' };
const usd = value => `$${value.toFixed(2)}`;
const form = (extra = {}) => ({ project: 'GGD', bought_on: '2026-12-03', shop: ' Example Hardware ', amount: '$1,022.19', tax: '1.69', note: '  ', ...extra });

describe('the form', () => {
  test('becomes what the API takes, amounts as text', () => {
    assert.deepEqual(purchases.purchaseBodyOf(form()), {
      body: { project: 'GGD', bought_on: '2026-12-03', shop: 'Example Hardware', amount_usd: '1022.19', tax_usd: '1.69', note: null, source: 'dashboard' },
    });
    const { body } = purchases.purchaseBodyOf(form({ project: '', tax: '', note: ' a drill ' }));
    assert.deepEqual([body.project, body.tax_usd, body.note], [null, null, 'a drill']);
  });

  test('says what is wrong', () => {
    for (const [extra, part] of [
      [{ amount: '' }, 'what was paid'], [{ amount: '0.00' }, 'what was paid'], [{ amount: '-5' }, 'what was paid'],
      [{ amount: '1,22' }, 'what was paid'], [{ amount: '12.345' }, 'what was paid'], [{ shop: '  ' }, 'where it was bought'],
      [{ bought_on: '' }, 'the day'], [{ tax: 'some' }, 'the tax'], [{ tax: '2000' }, 'more than what was paid'],
    ]) {
      const { error } = purchases.purchaseBodyOf(form(extra));
      assert.ok(error?.includes(part), `${JSON.stringify(extra)}: ${error}`);
    }
  });

  test('starts on today, as the clock here says', () => {
    assert.equal(purchases.apexDay(new Date(2026, 0, 5, 23, 59), null), '2026-01-05');
    assert.equal(purchases.emptyPurchaseForm('2026-01-05').bought_on, '2026-01-05');
  });

  test('has the API\'s limits', () => {
    const schemas = readFileSync(fileURLToPath(new URL('../../api/ledger_schemas.py', import.meta.url)), 'utf8');
    const create = schemas.slice(schemas.indexOf('class PurchaseCreate'), schemas.indexOf('class PurchaseItem'));
    assert.equal(Number(/shop: .*max_length=(\d+)/.exec(create)[1]), purchases.SHOP_MAX);
    assert.equal(Number(/note: .*max_length=(\d+)/.exec(create)[1]), purchases.NOTE_MAX);
  });
});

describe('what was just booked', () => {
  const item = (id, bought_on, project, amount_usd) => ({ id, bought_on, project, amount_usd, shop: 'x', tax_usd: null, note: null, source: 'dashboard', created_at: '' });
  const data = {
    days: 90, since: '2026-10-03', total_usd: 30.1, count: 2,
    projects: [{ project: GGD, total_usd: 30.1, count: 2 }],
    items: [item('a', '2026-12-20', GGD, 10), item('b', '2026-12-01', GGD, 20.1)],
  };

  test('is in the list by its day, and in the totals', () => {
    const next = purchases.withBooked(data, item('c', '2026-12-10', GGD, 0.2));
    assert.deepEqual(next.items.map(i => i.id), ['a', 'c', 'b']);
    assert.deepEqual([next.total_usd, next.count, next.projects], [30.3, 3, [{ project: GGD, total_usd: 30.3, count: 3 }]]);
    const shared = purchases.withBooked(data, item('d', '2026-10-04', null, 5));
    assert.deepEqual(shared.items.map(i => i.id), ['a', 'b', 'd']);
    assert.deepEqual(shared.projects[1], { project: null, total_usd: 5, count: 1 });
    assert.equal(data.count, 2);
  });

  test('is left alone when it is there already or older than the list', () => {
    assert.equal(purchases.withBooked(data, data.items[0]), data);
    assert.equal(purchases.withBooked(data, item('e', '2026-10-02', GGD, 5)), data);
  });
});

describe('how far back', () => {
  test('today is the day APEX has, not the browser', () => {
    const now = new Date('2027-01-01T03:00:00Z');
    assert.equal(purchases.apexDay(now, { timezone: 'America/Chicago' }), '2026-12-31');
    assert.equal(purchases.apexDay(now, { timezone: 'Asia/Tokyo' }), '2027-01-01');
  });

  test('what was just booked is always in the list, so it can be removed', () => {
    const today = '2026-12-31';
    assert.equal(purchases.spanWith('2026-12-31', today, 365), 365);
    assert.equal(purchases.spanWith('2026-01-01', today, 365), 365);
    assert.equal(purchases.spanWith('2025-12-31', today, 365), 36_500);
    assert.equal(purchases.spanWith('2026-06-01', today, 90), 365);
    assert.equal(purchases.spanWith('2026-06-01', today, 36_500), 36_500);
    assert.equal(purchases.spanWith('2000-01-01', today, 90), 36_500);
    const router = readFileSync(fileURLToPath(new URL('../../api/routers/ledger.py', import.meta.url)), 'utf8');
    const most = Number(/list_purchases\(days: int = Query\(90, ge=1, le=([\d_]+)\)/.exec(router)[1].replace('_', ''));
    assert.ok(purchases.SPANS.every(s => s.days <= most));
  });

  test('more rows can be asked for, up to what the API takes', () => {
    assert.equal(purchases.purchasesPath(365), '/api/ledger/purchases?days=365&most=200');
    assert.equal(purchases.purchasesPath(90, 5100), '/api/ledger/purchases?days=90&most=5000');
    const python = readFileSync(fileURLToPath(new URL('../../ledger/purchases.py', import.meta.url)), 'utf8');
    assert.equal(Number(/^LISTED = (\d+)/m.exec(python)[1]), purchases.ROWS);
    assert.equal(Number(/^MOST_LISTED = (\d+)/m.exec(python)[1]), purchases.ROWS_MAX);
  });
});

describe('texts', () => {
  test('the total, by project', () => {
    const data = { days: 365, since: '2026-01-01', total_usd: 41.19, count: 2, items: [], projects: [{ project: GGD, total_usd: 22.19, count: 1 }, { project: null, total_usd: 19, count: 1 }] };
    assert.equal(purchases.totalText(data, usd), '$41.19 in 2 purchases (the last year): GGD $22.19, shared $19.00');
    assert.equal(purchases.totalText({ ...data, days: 90, count: 0, projects: [] }, usd), 'Nothing booked (the last 90 days).');
  });

  test('errors', () => {
    assert.equal(purchases.purchaseError('book it', 409, 'It is booked already'), 'It is booked already.');
    assert.match(purchases.purchaseError('book it', null, null), /Check the list before you try again/);
    assert.match(purchases.purchaseError('book it', 422, null), /refused/);
  });
});
