// Tests for lib/ledger.ts: Ledger's register on the Costs page, its vendor form and its texts.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/ledger.ts', import.meta.url));
const nodeRequire = createRequire(modulePath);
const ts = nodeRequire('typescript');

function load(path, require) {
  const { outputText } = ts.transpileModule(readFileSync(path, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  const compiled = { exports: {} };
  new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
  return compiled.exports;
}

// lib/ledger.ts takes usd() from lib/costs.ts
const costs = load(fileURLToPath(new URL('../lib/costs.ts', import.meta.url)), nodeRequire);
const ledger = load(modulePath, (name) => (name === './costs' ? costs : nodeRequire(name)));

const rules = readFileSync(fileURLToPath(new URL('../../ledger/rules.py', import.meta.url)), 'utf8');
const pyTuple = (name) => {
  const match = rules.match(new RegExp(`^${name}\\s*=\\s*\\(([^)]*)\\)`, 'm'));
  assert.ok(match, `${name} not found in src/ledger/rules.py`);
  return [...match[1].matchAll(/"([^"]+)"/g)].map(m => m[1]);
};

const GGD = { id: 'p1', apex_id: 'CONT-001', key: 'GGD', name: 'GearGame Daily' };
const DCL = { id: 'p2', apex_id: 'SAAS-001', key: 'DCL', name: 'DIY Cutlist' };

const vendor = (extra = {}) => ({
  id: 'v1', name: 'Sentry', category: 'monitoring', plan: null, billing: 'fixed-monthly',
  amount_usd: 26, monthly_usd: 26, renews_on: null, status: 'active', notes: null, source: 'hunter',
  shared_pct: 0, projects: [], created_at: null, updated_at: null, ...extra,
});

const dep = (project, extra = {}) => ({
  project, vendor_id: 'v1', vendor: 'Sentry', category: 'monitoring', vendor_status: 'active',
  purpose: 'Errors', criticality: 'critical', status: 'in-use', share_pct_set: null, share_pct: 50,
  monthly_usd: 13, docs_monthly_usd: null, docs_differ: false, ...extra,
});

const projectRow = (project, dependencies) => ({ project, dependencies });

describe('lists', () => {
  test('match src/ledger/rules.py', () => {
    assert.deepEqual(ledger.CATEGORIES, pyTuple('VENDOR_CATEGORIES'));
    assert.deepEqual(ledger.BILLING, pyTuple('BILLING'));
    assert.deepEqual(ledger.VENDOR_STATUSES, pyTuple('VENDOR_STATUSES'));
    for (const b of ledger.BILLING) assert.ok(ledger.BILLING_LABELS[b], b);
  });

  test('every money status has a label and a tone', () => {
    const register = readFileSync(fileURLToPath(new URL('../../ledger/register.py', import.meta.url)), 'utf8');
    const statuses = [...register.match(/^MONEY_STATUSES = \(([^)]*)\)/m)[1].matchAll(/"([^"]+)"/g)].map(m => m[1]);
    assert.deepEqual(Object.keys(ledger.MONEY_LABELS).sort(), [...statuses].sort());
    assert.deepEqual(Object.keys(ledger.MONEY_TONES).sort(), [...statuses].sort());
  });
});

describe('texts', () => {
  test('prices say what is unknown', () => {
    assert.equal(ledger.priceText({ billing: 'fixed-annual', amount_usd: 12 }), '$12.00 a year');
    assert.equal(ledger.priceText({ billing: 'free', amount_usd: null }), 'free');
    assert.equal(ledger.priceText({ billing: null, amount_usd: null }), 'unknown');
    assert.equal(ledger.priceText({ billing: 'fixed-monthly', amount_usd: null }), 'unknown, a month');
    assert.equal(ledger.priceText({ billing: null, amount_usd: 5 }), '$5.00, billing unknown');
    assert.equal(ledger.monthlyText(null), 'unknown');
    assert.equal(ledger.monthlyText(2.5), '$2.50');
  });

  test('a window as a month', () => {
    assert.equal(ledger.perMonth(45, 90), 15);
    assert.equal(ledger.perMonth(9, 30), 9);
    assert.equal(ledger.perMonth(7, 7), 30);
  });

  test('renewals', () => {
    assert.equal(ledger.renewalText(0), 'today');
    assert.equal(ledger.renewalText(1), 'tomorrow');
    assert.equal(ledger.renewalText(12), 'in 12 days');
    assert.equal(ledger.renewalText(-1), 'yesterday (passed)');
    assert.equal(ledger.renewalText(-4), '4 days ago (passed)');
  });

  test('used by', () => {
    const v = vendor({ projects: [
      { project: DCL, status: 'in-use', share_pct: 60 },
      { project: GGD, status: 'planned', share_pct: 0 },
    ], shared_pct: 40 });
    assert.equal(ledger.usedByText(v), 'DCL 60%, GGD planned, shared 40%');
    assert.equal(ledger.usedByText(vendor({ shared_pct: 100 })), 'shared');
    assert.equal(ledger.usedByText(vendor({ projects: [{ project: GGD, status: 'in-use', share_pct: 100 / 3 }] })), 'GGD 33.3%');
  });
});

describe('uses', () => {
  test('parse keys, shares and planned', () => {
    assert.deepEqual(ledger.parseUses('ggd, DCL 60%,  vlf planned , '), { uses: [
      { key: 'GGD', share_pct: null, status: 'in-use' },
      { key: 'DCL', share_pct: 60, status: 'in-use' },
      { key: 'VLF', share_pct: null, status: 'planned' },
    ] });
    assert.deepEqual(ledger.parseUses(''), { uses: [] });
    assert.match(ledger.parseUses('G').error, /Not a project key/);
    assert.match(ledger.parseUses('GGD, ggd').error, /named twice/);
    assert.match(ledger.parseUses('GGD 120%').error, /at most 100%/);
    assert.match(ledger.parseUses('GGD sixty').error, /not a share/);
  });

  test('round trip through the form text', () => {
    const uses = ledger.parseUses('GGD 25.5%, DCL planned, VLF').uses;
    assert.equal(ledger.usesText(uses), 'GGD 25.5%, DCL planned, VLF');
  });

  test('a vendor\'s uses come from the projects, as entered', () => {
    const data = { projects: [
      projectRow(GGD, [dep(GGD, { share_pct_set: 70, share_pct: 70 })]),
      projectRow(DCL, [dep(DCL, { status: 'planned', share_pct: 0 })]),
      projectRow({ ...GGD, id: 'p3', key: null }, [dep({ ...GGD, key: null })]),
    ] };
    assert.deepEqual(ledger.vendorUses(data, 'v1'), [
      { key: 'DCL', share_pct: null, status: 'planned', purpose: 'Errors', criticality: 'critical' },
      { key: 'GGD', share_pct: 70, status: 'in-use', purpose: 'Errors', criticality: 'critical' },
    ]);
    assert.deepEqual(ledger.vendorUses(data, 'other'), []);
  });

  test('saving sets what changed and removes what was taken out', () => {
    const before = [
      { key: 'DCL', share_pct: null, status: 'in-use', purpose: 'Errors', criticality: 'critical' },
      { key: 'GGD', share_pct: 70, status: 'in-use', purpose: null, criticality: 'important' },
    ];
    const after = ledger.parseUses('DCL, GGD 50%, VLF planned').uses;
    assert.deepEqual(ledger.diffUses(before, after), [
      { action: 'put', key: 'GGD', body: { purpose: null, criticality: 'important', status: 'in-use', share_pct: 50 } },
      { action: 'put', key: 'VLF', body: { purpose: null, criticality: 'important', status: 'planned', share_pct: null } },
    ]);
    assert.deepEqual(ledger.diffUses(before, ledger.parseUses('GGD 70%').uses), [
      { action: 'remove', key: 'DCL' },
    ]);
    assert.deepEqual(ledger.diffUses(before, ledger.parseUses('DCL, GGD 70%').uses), []);
  });
});

describe('vendor form', () => {
  test('a new vendor starts unknown', () => {
    const form = ledger.emptyVendorForm();
    assert.equal(form.billing, '');
    assert.equal(form.amount_usd, '');
    assert.equal(form.status, 'active');
  });

  test('empty values stay unknown', () => {
    const result = ledger.vendorBodyOf({ ...ledger.emptyVendorForm(), name: ' Railway ', uses: 'GGD' });
    assert.deepEqual(result.body, {
      name: 'Railway', category: 'other', plan: null, billing: null, amount_usd: null,
      renews_on: null, status: 'active', notes: null,
    });
    assert.deepEqual(result.uses, [{ key: 'GGD', share_pct: null, status: 'in-use' }]);
  });

  test('amounts and dates', () => {
    const base = { ...ledger.emptyVendorForm(), name: 'x' };
    assert.equal(ledger.vendorBodyOf({ ...base, amount_usd: '$1,200.456' }).body.amount_usd, 1200.46);
    assert.equal(ledger.vendorBodyOf({ ...base, amount_usd: '0' }).body.amount_usd, 0);
    assert.match(ledger.vendorBodyOf({ ...base, amount_usd: '-1' }).error, /0 or more/);
    assert.match(ledger.vendorBodyOf({ ...base, amount_usd: 'ten' }).error, /number/);
    assert.match(ledger.vendorBodyOf({ ...base, renews_on: 'soon' }).error, /date/);
    assert.match(ledger.vendorBodyOf({ ...base, name: '  ' }).error, /name/);
    assert.match(ledger.vendorBodyOf({ ...base, billing: 'weekly' }).error, /bills/);
    assert.match(ledger.vendorBodyOf({ ...base, uses: 'G' }).error, /project key/);
  });

  test('an edit opens with what was entered', () => {
    const v = vendor({ plan: 'Team', renews_on: '2027-01-05', amount_usd: 26 });
    const data = { projects: [projectRow(GGD, [dep(GGD)]), projectRow(DCL, [dep(DCL, { share_pct_set: 25 })])] };
    const form = ledger.vendorFormOf(v, data);
    assert.equal(form.amount_usd, '26');
    assert.equal(form.plan, 'Team');
    assert.equal(form.uses, 'DCL 25%, GGD');
    assert.equal(ledger.vendorFormOf(vendor({ amount_usd: null, billing: null }), { projects: [] }).amount_usd, '');
  });

  test('a use another window removed counts as removed', () => {
    const remove = { action: 'remove', key: 'DCL' };
    const put = { action: 'put', key: 'DCL', body: {} };
    assert.equal(ledger.removedAlready(remove, 404, 'DCL does not use this vendor'), true);
    assert.equal(ledger.removedAlready(remove, 404, 'Vendor not found'), false);
    assert.equal(ledger.removedAlready(remove, 404, null), false);
    assert.equal(ledger.removedAlready(put, 404, 'DCL does not use this vendor'), false);
    assert.equal(ledger.removedAlready(remove, 500, 'x'), false);
  });

  test('a save that fails part way says what was saved', () => {
    assert.equal(ledger.partlySaved('Could not save the vendor.', 0), 'Could not save the vendor.');
    assert.match(ledger.partlySaved('Could not save the vendor.', 2), /^Could not save the vendor\. The other changes before it were saved/);
  });

  test('only a docs figure that differs can take Ledger\'s', () => {
    const differs = { projects: [projectRow(GGD, [dep(GGD, { docs_monthly_usd: 20, docs_differ: true })])] };
    const gap = { field: 'docs', text: 'which is right?', project: GGD, vendor_id: 'v1' };
    assert.equal(ledger.docsFixPath(differs, gap), '/api/ledger/vendors/v1/projects/GGD/docs');
    // Planned vendors and docs costs with no vendor have a docs gap too, with nothing to take
    assert.equal(ledger.docsFixPath({ projects: [projectRow(GGD, [dep(GGD)])] }, gap), null);
    assert.equal(ledger.docsFixPath(differs, { ...gap, vendor_id: null }), null);
    assert.equal(ledger.docsFixPath(differs, { ...gap, field: 'amount' }), null);
    assert.equal(ledger.docsFixPath(differs, { ...gap, project: { ...GGD, key: null } }), null);
    assert.equal(ledger.docsFixPath(differs, { ...gap, project: DCL }), null);
  });

  test('paths and errors', () => {
    assert.equal(ledger.vendorPath(), '/api/ledger/vendors');
    assert.equal(ledger.vendorPath('a b'), '/api/ledger/vendors/a%20b');
    assert.equal(ledger.vendorPath('v1', 'GGD'), '/api/ledger/vendors/v1/projects/GGD');
    assert.match(ledger.saveError(404, null), /no longer there/);
    assert.equal(ledger.saveError(409, 'A vendor with that name exists'), 'A vendor with that name exists');
    assert.equal(ledger.saveError(422, 'No live project with key ZZZ'), 'No live project with key ZZZ');
    assert.equal(ledger.saveError(500, null), 'Could not save the vendor.');
  });
});
