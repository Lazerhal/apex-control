// Tests for lib/approvals.ts: the Approvals page's groups, order, counts, paths and messages.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/approvals.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const lib = compiled.exports;

const req = (n, extra = {}) => ({
  id: `00000000-0000-0000-0000-00000000000${n}`,
  number: n,
  key: `A-${n}`,
  project_id: null,
  project_key: null,
  type: 'test.thing',
  level: 'L2',
  title: `Request ${n}`,
  description: 'why',
  proposed_action: {},
  undo: null,
  outcome: null,
  outcome_at: null,
  apex_may_act: false,
  requested_by: 'sentinel',
  status: 'pending',
  expires_at: null,
  telegram_message_id: null,
  decided_by: null,
  responded_at: null,
  response_note: null,
  confirm_expires_at: null,
  created_at: new Date(Date.UTC(2026, 11, 21, 0, 0, n)).toISOString(),
  updated_at: new Date(Date.UTC(2026, 11, 21, 0, 0, n)).toISOString(),
  ...extra,
});

// The API's own lists, read from src/approval_rules.py, so the page cannot drift from them
const rules = readFileSync(fileURLToPath(new URL('../../approval_rules.py', import.meta.url)), 'utf8');
const pyStrings = (name) => {
  const match = rules.match(new RegExp(`^${name}\\s*=\\s*(?:frozenset\\(\\{)?\\(?([^)}]*)`, 'm'));
  assert.ok(match, `${name} not found in src/approval_rules.py`);
  return [...match[1].matchAll(/"([^"]+)"/g)].map(m => m[1]);
};

describe('the lists match src/approval_rules.py', () => {
  test('statuses and levels', () => {
    assert.deepEqual(lib.STATUSES, pyStrings('STATUSES'));
    assert.deepEqual(lib.LEVELS, pyStrings('LEVELS'));
    const names = rules.match(/^LEVEL_NAMES = \{([^}]*)\}/m)[1];
    assert.deepEqual(lib.LEVEL_NAMES,
      Object.fromEntries([...names.matchAll(/"(L\d)": "([^"]+)"/g)].map(m => [m[1], m[2]])));
    assert.deepEqual(Object.values(lib.GROUP_STATUSES).flat().sort(), [...lib.STATUSES].sort());
  });
  test('waiting is exactly OPEN', () => {
    assert.deepEqual([...lib.GROUP_STATUSES.waiting].sort(), pyStrings('OPEN').sort());
  });
  test('the confirm window', () => {
    const seconds = Number(rules.match(/^CONFIRM_SECONDS\s*=\s*(\d+)/m)[1]);
    assert.equal(lib.CONFIRM_SECONDS, seconds);
  });
});

describe('groups and decisions', () => {
  test('each status in its group; an unknown one waits', () => {
    assert.equal(lib.statusGroup('pending'), 'waiting');
    assert.equal(lib.statusGroup('awaiting_confirm'), 'waiting');
    assert.equal(lib.statusGroup('approved'), 'approved');
    assert.equal(lib.statusGroup('rejected'), 'rejected');
    assert.equal(lib.statusGroup('expired'), 'ended');
    assert.equal(lib.statusGroup('cancelled'), 'ended');
    assert.equal(lib.statusGroup('something-new'), 'waiting');
  });
  test('only known waiting statuses offer Approve and Reject', () => {
    assert.ok(lib.canDecide({ status: 'pending' }));
    assert.ok(lib.canDecide({ status: 'awaiting_confirm' }));
    for (const s of ['approved', 'rejected', 'expired', 'cancelled', 'something-new']) {
      assert.ok(!lib.canDecide({ status: s }), s);
    }
  });
});

describe('sortApprovals', () => {
  test('waiting first, longest wait first; then newest first', () => {
    const list = [req(1, { status: 'approved' }), req(2), req(3, { status: 'rejected' }),
      req(4, { status: 'awaiting_confirm' }), req(5)];
    assert.deepEqual(lib.sortApprovals(list).map(r => r.number), [2, 4, 5, 3, 1]);
  });
  test('does not change the list it is given', () => {
    const list = [req(2), req(1)];
    lib.sortApprovals(list);
    assert.deepEqual(list.map(r => r.number), [2, 1]);
  });
});

describe('filterApprovals and countApprovals', () => {
  const list = [req(1), req(2, { status: 'approved', title: 'Deploy APX', project_key: 'APX' }),
    req(3, { status: 'expired' }), req(4, { level: 'L3', status: 'awaiting_confirm' }),
    req(5, { level: 'L4', status: 'approved', decided_by: 'auto' })];
  test('by group', () => {
    assert.deepEqual(lib.filterApprovals(list, { group: 'waiting' }).map(r => r.number), [1, 4]);
    assert.deepEqual(lib.filterApprovals(list, { group: 'ended' }).map(r => r.number), [3]);
    assert.equal(lib.filterApprovals(list, { group: 'all' }).length, 5);
  });
  test('by words, all of them, in any case', () => {
    assert.deepEqual(lib.filterApprovals(list, { search: 'apx deploy' }).map(r => r.number), [2]);
    assert.deepEqual(lib.filterApprovals(list, { search: 'A-3' }).map(r => r.number), [3]);
    assert.equal(lib.filterApprovals(list, { search: 'nothing-like-it' }).length, 0);
  });
  test('counts', () => {
    assert.deepEqual(lib.countApprovals(list),
      { total: 5, waiting: 2, approved: 2, rejected: 0, ended: 1, confirmWaiting: 1, automatic: 1 });
  });
});

describe('levels', () => {
  test('a level with its name', () => {
    assert.equal(lib.levelLabel('L3'), 'L3 Confirm, then execute');
    assert.equal(lib.levelLabel('L9'), 'L9');
  });
  test('the Approve button says what it does', () => {
    assert.equal(lib.approveLabel('L1'), 'Mark as seen');
    assert.equal(lib.approveLabel('L2'), 'Approve');
    assert.equal(lib.approveLabel('L3'), 'Approve (then confirm)');
  });
});

describe('the confirm countdown', () => {
  const now = Date.UTC(2026, 11, 21, 12, 0, 0);
  test('whole seconds left, never below 0', () => {
    assert.equal(lib.secondsLeft(new Date(now + 59_500).toISOString(), now), 60);
    assert.equal(lib.secondsLeft(new Date(now + 1000).toISOString(), now), 1);
    assert.equal(lib.secondsLeft(new Date(now).toISOString(), now), 0);
    assert.equal(lib.secondsLeft(new Date(now - 5000).toISOString(), now), 0);
    assert.equal(lib.secondsLeft(null, now), 0);
    assert.equal(lib.secondsLeft('not a time', now), 0);
  });
});

describe('paths and messages', () => {
  test('a decision path uses the id, encoded', () => {
    assert.equal(lib.decisionPath(req(1), 'approve'), '/api/approvals/00000000-0000-0000-0000-000000000001/approve');
    assert.equal(lib.decisionPath({ id: '../x?y' }, 'reject'), '/api/approvals/..%2Fx%3Fy/reject');
  });
  test('a Ventures draft is approved in the version that was shown', () => {
    assert.deepEqual(lib.approveBody({ proposed_action: { draft: { version: 2 } } }), { draft_version: 2 });
    for (const proposed_action of [{}, { draft: null }, { draft: 'x' }, { draft: {} }, null]) {
      assert.equal(lib.approveBody({ proposed_action }), undefined);
    }
  });
  test('errors say what happened', () => {
    assert.equal(lib.decisionError('A-1', 'approve', 403), 'Only the owner may approve A-1.');
    assert.equal(lib.decisionError('A-1', 'reject', 404), 'A-1 no longer exists.');
    assert.equal(lib.decisionError('A-1', 'confirm', 409, 'Wrong code for A-1.'), 'Wrong code for A-1.');
    assert.equal(lib.decisionError('A-1', 'confirm', 409), 'A-1 changed before it could be confirmed. Check the list.');
    assert.equal(lib.decisionError('A-1', 'approve', 409), 'A-1 changed before it could be approved. Check the list.');
    assert.equal(lib.decisionError('A-1', 'reject', null), 'Could not reject A-1.');
  });
  test('the proposed action is shown as JSON, or says there is none', () => {
    assert.equal(lib.actionText({}), '(nothing more than the description)');
    assert.equal(lib.actionText(null), '(nothing more than the description)');
    assert.equal(lib.actionText({ a: 1 }), '{\n  "a": 1\n}');
    assert.ok(lib.actionText({ a: 'x'.repeat(100) }, 20).endsWith('…'));
  });
  test('who decided, in words', () => {
    assert.equal(lib.decidedBy('auto'), 'automatically (L4)');
    assert.equal(lib.decidedBy('telegram'), 'you, in Telegram');
    assert.equal(lib.decidedBy('dashboard:hunter'), 'you, on the dashboard');
    assert.equal(lib.decidedBy('timeout'), 'nobody, it expired');
    assert.equal(lib.decidedBy('sentinel'), 'sentinel');
    assert.equal(lib.decidedBy(null), '');
  });
});
