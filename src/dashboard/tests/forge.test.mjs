// Tests for lib/forge.ts: the Forge page's sorting, filtering, counts and safe PR links.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/forge.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const forge = compiled.exports;

const cr = (n, extra = {}) => ({
  id: `cr-${n}`,
  key: `APX-${n}`,
  project_id: 'p1',
  project_key: 'APX',
  requested_by: 'telegram',
  text: `change ${n}`,
  model: 'claude',
  status: 'queued',
  branch: null,
  worktree_path: null,
  pr_url: null,
  pr_number: null,
  turns_used: 0,
  error: null,
  created_at: new Date(Date.UTC(2026, 11, 1, 0, 0, n)).toISOString(),
  updated_at: new Date(Date.UTC(2026, 11, 1, 0, 0, n)).toISOString(),
  finished_at: null,
  ...extra,
});

// The API's own lists, read from src/forge_rules.py, so the page cannot drift from them
const rules = readFileSync(fileURLToPath(new URL('../../forge_rules.py', import.meta.url)), 'utf8');
const pyStrings = (name) => {
  const match = rules.match(new RegExp(`^${name}\\s*=\\s*(?:frozenset\\(\\{)?\\(?([^)}]*)`, 'm'));
  assert.ok(match, `${name} not found in src/forge_rules.py`);
  return [...match[1].matchAll(/"([^"]+)"/g)].map(m => m[1]);
};

describe('statusGroup and canCancel', () => {
  test('puts each status in its group', () => {
    for (const s of ['queued', 'planning', 'building']) assert.equal(forge.statusGroup(s), 'active');
    assert.equal(forge.statusGroup('review'), 'review');
    assert.equal(forge.statusGroup('approved'), 'merge');
    for (const s of ['merged', 'rejected', 'failed', 'cancelled']) assert.equal(forge.statusGroup(s), 'finished');
  });
  test('knows exactly the statuses in src/forge_rules.py, in its order', () => {
    const apiStatuses = pyStrings('CR_STATUSES');
    assert.equal(apiStatuses.length, 9);
    assert.deepEqual(forge.STATUS_ORDER, apiStatuses);
    assert.deepEqual(Object.values(forge.GROUP_STATUSES).flat().sort(), [...apiStatuses].sort());
  });
  test('counts as finished exactly FINISHED in src/forge_rules.py', () => {
    const finished = pyStrings('FINISHED');
    assert.equal(finished.length, 4);
    assert.deepEqual([...forge.GROUP_STATUSES.finished].sort(), [...finished].sort());
  });
  test('has a label for every group, in order', () => {
    assert.deepEqual(forge.GROUP_ORDER, ['review', 'merge', 'active', 'finished']);
    for (const g of forge.GROUP_ORDER) assert.ok(forge.GROUP_LABELS[g]);
  });
  test('never hides an unknown status as finished, and offers no cancel for it', () => {
    assert.equal(forge.statusGroup('paused'), 'active');
    assert.equal(forge.canCancel({ status: 'paused' }), false);
  });
  test('offers cancel only before a request is finished', () => {
    assert.equal(forge.canCancel({ status: 'queued' }), true);
    assert.equal(forge.canCancel({ status: 'building' }), true);
    assert.equal(forge.canCancel({ status: 'review' }), true);
    assert.equal(forge.canCancel({ status: 'approved' }), true);
    assert.equal(forge.canCancel({ status: 'failed' }), false);
    assert.equal(forge.canCancel({ status: 'merged' }), false);
    assert.equal(forge.canCancel({ status: 'cancelled' }), false);
  });
  test('offers hide only for a finished request that still shows', () => {
    for (const s of forge.STATUS_ORDER) {
      assert.equal(forge.canHide({ status: s, hidden_at: null }), forge.GROUP_STATUSES.finished.includes(s), s);
      assert.equal(forge.canHide({ status: s, hidden_at: '2026-12-30T00:00:00Z' }), false, s);
    }
    assert.equal(forge.canHide({ status: 'paused', hidden_at: null }), false);
  });
});

describe('safePrUrl', () => {
  test('keeps an https GitHub link', () => {
    assert.equal(forge.safePrUrl('https://github.com/Lazerhal/apex-control/pull/61'),
      'https://github.com/Lazerhal/apex-control/pull/61');
  });
  test('drops anything that is not an https GitHub link', () => {
    for (const bad of [
      null, undefined, '', 'not a url', 'javascript:alert(1)', 'JaVaScRiPt:alert(1)',
      'http://github.com/a/b/pull/1', 'https://evil.example/pull/1', 'https://github.com.evil.example/x',
      'https://user:pass@github.com/a/b/pull/1', 'data:text/html,hi',
    ]) {
      assert.equal(forge.safePrUrl(bad), null, String(bad));
    }
  });
  test('labels the link with the PR number when known', () => {
    assert.equal(forge.prLabel({ pr_number: 61 }), '#61');
    assert.equal(forge.prLabel({ pr_number: null }), 'PR');
  });
});

describe('sortRequests', () => {
  test('puts review first, then work in progress by stage, then finished, newest first', () => {
    const list = [
      cr(1, { status: 'merged' }),
      cr(2, { status: 'queued' }),
      cr(3, { status: 'building' }),
      cr(4, { status: 'review' }),
      cr(5, { status: 'failed' }),
      cr(6, { status: 'queued' }),
      cr(7, { status: 'approved' }),
    ];
    assert.deepEqual(forge.sortRequests(list).map(c => c.key),
      ['APX-4', 'APX-7', 'APX-6', 'APX-2', 'APX-3', 'APX-5', 'APX-1']);
  });
  test('does not change the list it was given', () => {
    const list = [cr(1, { status: 'merged' }), cr(2)];
    forge.sortRequests(list);
    assert.deepEqual(list.map(c => c.key), ['APX-1', 'APX-2']);
  });
  test('settles ties by key', () => {
    const at = cr(1).created_at;
    const list = [cr(2, { created_at: at }), cr(1, { created_at: at })];
    assert.deepEqual(forge.sortRequests(list).map(c => c.key), ['APX-1', 'APX-2']);
  });
});

describe('filterRequests', () => {
  const list = [
    cr(1, { status: 'review', text: 'Add a Forge page' }),
    cr(2, { status: 'building', project_key: 'GGD', key: 'GGD-2', branch: 'forge/GGD-2' }),
    cr(3, { status: 'failed', requested_by: 'hunter' }),
  ];
  test('filters by group', () => {
    assert.deepEqual(forge.filterRequests(list, { group: 'review' }).map(c => c.key), ['APX-1']);
    assert.deepEqual(forge.filterRequests(list, { group: 'merge' }).map(c => c.key), []);
    assert.deepEqual(forge.filterRequests(list, { group: 'active' }).map(c => c.key), ['GGD-2']);
    assert.deepEqual(forge.filterRequests(list, { group: 'finished' }).map(c => c.key), ['APX-3']);
    assert.equal(forge.filterRequests(list, { group: 'all' }).length, 3);
  });
  test('filters by project', () => {
    assert.deepEqual(forge.filterRequests(list, { project: 'GGD' }).map(c => c.key), ['GGD-2']);
    assert.equal(forge.filterRequests(list, { project: 'all' }).length, 3);
  });
  test('searches key, text, branch and requester, every word, any case', () => {
    assert.deepEqual(forge.filterRequests(list, { search: 'forge PAGE' }).map(c => c.key), ['APX-1']);
    assert.deepEqual(forge.filterRequests(list, { search: 'forge/ggd' }).map(c => c.key), ['GGD-2']);
    assert.deepEqual(forge.filterRequests(list, { search: 'hunter' }).map(c => c.key), ['APX-3']);
    assert.deepEqual(forge.filterRequests(list, { search: 'apx-1' }).map(c => c.key), ['APX-1']);
    assert.equal(forge.filterRequests(list, { search: '   ' }).length, 3);
    assert.equal(forge.filterRequests(list, { search: 'nothing here' }).length, 0);
  });
});

describe('counts and options', () => {
  test('counts each group and the failures', () => {
    const counts = forge.countRequests([
      { status: 'queued' }, { status: 'building' }, { status: 'review' }, { status: 'approved' },
      { status: 'failed' }, { status: 'merged' }, { status: 'failed' },
    ]);
    assert.deepEqual(counts, { total: 7, review: 1, merge: 1, active: 2, finished: 3, failed: 2 });
  });
  test('never counts a hidden request, also while the page shows it', () => {
    const counts = forge.countRequests([
      { status: 'failed', hidden_at: '2026-12-30T00:00:00Z' }, { status: 'failed', hidden_at: null },
    ]);
    assert.deepEqual(counts, { total: 1, review: 0, merge: 0, active: 0, finished: 1, failed: 1 });
  });
  test('lists each project key once, sorted', () => {
    assert.deepEqual(forge.projectOptions([{ project_key: 'GGD' }, { project_key: 'APX' }, { project_key: 'GGD' }]),
      ['APX', 'GGD']);
  });
});

describe('text helpers', () => {
  test('summary makes one line and cuts long text', () => {
    assert.equal(forge.summary('  Add\n\na  page  '), 'Add a page');
    const long = forge.summary('x'.repeat(300), 20);
    assert.equal(long.length, 20);
    assert.ok(long.endsWith('…'));
  });
  test('ago picks the largest whole unit', () => {
    const now = Date.UTC(2026, 11, 21, 12, 0, 0);
    const at = (s) => new Date(now - s * 1000).toISOString();
    assert.equal(forge.ago(at(5), now), 'just now');
    assert.equal(forge.ago(at(-30), now), 'just now');
    assert.equal(forge.ago(at(5 * 60), now), '5m ago');
    assert.equal(forge.ago(at(3 * 3600), now), '3h ago');
    assert.equal(forge.ago(at(3 * 86400), now), '3d ago');
  });
});

describe('queries and errors', () => {
  test('requestQuery sets the limit', () => {
    assert.equal(forge.requestQuery({ limit: 500 }), '?limit=500');
    assert.equal(forge.requestQuery({}), '');
  });
  test('requestQuery asks for hidden requests only when wanted', () => {
    assert.equal(forge.requestQuery({ limit: 500, includeHidden: true }), '?include_hidden=true&limit=500');
    assert.equal(forge.requestQuery({ includeHidden: false }), '');
  });
  test('hidePath uses the id, and hideError says what happened', () => {
    assert.equal(forge.hidePath({ id: 'a/b' }, true), '/api/change-requests/a%2Fb/hide');
    assert.equal(forge.hidePath({ id: 'x' }, false), '/api/change-requests/x/unhide');
    assert.match(forge.hideError('APX-3', true, 409), /APX-3 is under way again/);
    assert.match(forge.hideError('APX-3', true, 404), /no longer exists/);
    assert.equal(forge.hideError('APX-3', false, null), 'Could not unhide APX-3.');
  });
  test('cancelQuery cancels only from the status shown', () => {
    assert.equal(forge.cancelQuery('review'), '?only_from=review');
  });
  test('cancelPath uses the id, never the key', () => {
    assert.equal(forge.cancelPath({ id: '0b8f6c1e-1111-4222-8333-444455556666', status: 'approved' }),
      '/api/change-requests/0b8f6c1e-1111-4222-8333-444455556666/cancel?only_from=approved');
  });
  test('cancelError explains a status that moved on', () => {
    assert.match(forge.cancelError('APX-3', 409), /APX-3 changed/);
    assert.match(forge.cancelError('APX-3', 404), /no longer exists/);
    assert.equal(forge.cancelError('APX-3', null), 'Could not cancel APX-3.');
  });
});
