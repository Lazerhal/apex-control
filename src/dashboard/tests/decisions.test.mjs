// Tests for lib/decisions.ts: the Decisions page's filters and its form.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/decisions.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const lib = compiled.exports;

const APX = { id: 'p1', apex_id: 'APEX-1', key: 'APX', name: 'APEX' };
const OLD = { id: 'p2', apex_id: 'APEX-2', key: null, name: 'Loose' };

const decision = (extra = {}) => ({
  id: 'd1', ref: 'D-001', project: APX, date: '2026-12-30', title: 'Backups go to Drive',
  decision_made: 'Backups go to Drive', rationale: 'Free up to 15 GB', context: null,
  options_considered: ['A NAS'], revisit_trigger: null, made_by: 'Hunter', replaced_by: null, replaces: [],
  ...extra,
});

describe('filterDecisions', () => {
  const list = [
    decision({ id: 'd3', ref: 'D-002', title: 'Backblaze', decision_made: 'Backblaze', options_considered: [] }),
    decision({ replaced_by: 'D-002' }),
    decision({ id: 'd2', project: OLD, title: 'No ads', decision_made: 'No ads', options_considered: [] }),
  ];
  const ids = (filter) => lib.filterDecisions(list, filter).map(d => d.id);

  test('replaced ones only when asked for, by project and by words', () => {
    assert.deepEqual(ids({}), ['d3', 'd2']);
    assert.deepEqual(ids({ replaced: true }), ['d3', 'd1', 'd2']);
    assert.deepEqual(ids({ project: 'p2' }), ['d2']);
    assert.deepEqual(ids({ project: 'all', replaced: true, search: 'NAS 15' }), ['d1']);
    assert.deepEqual(ids({ search: 'd-002' }), ['d3']);
  });

  test('the projects that have some, once each', () => {
    assert.deepEqual(lib.projectsOf(list).map(lib.projectLabel), ['APEX-2', 'APX']);
  });
});

test('every page of decisions is read, and one that comes twice is kept once', async () => {
  const list = ['a', 'b', 'c', 'd', 'e'].map(id => decision({ id }));
  const asked = [];
  const pages = (total) => async (path) => {
    asked.push(path);
    const offset = Number(new URL(path, 'http://x').searchParams.get('offset') ?? 0);
    // Another was logged after the first page: the second starts one earlier
    const from = offset ? offset - 1 : 0;
    return { total, decisions: list.slice(from, from + 2) };
  };
  assert.deepEqual((await lib.allDecisions(pages(5))).map(d => d.id), ['a', 'b', 'c', 'd', 'e']);
  assert.deepEqual(asked, ['/api/decisions', '/api/decisions?offset=2', '/api/decisions?offset=4']);
  asked.length = 0;
  assert.equal((await lib.allDecisions(pages(2))).length, 2);
  assert.deepEqual(asked, ['/api/decisions']);
  // Fewer than it said: it stops at an empty page
  assert.equal((await lib.allDecisions(async (path) => ({ total: 9, decisions: path.includes('?') ? [] : list }))).length, 5);
});

test('one that was just saved is in the list without loading it again', () => {
  const list = [
    decision({ id: 'd3', ref: 'D-002', date: '2026-12-29' }),
    decision({ id: 'd2', project: OLD, date: '2026-12-28' }),
    decision({ date: '2026-12-28' }),
  ];
  const seen = (saved) => lib.withSaved(list, saved).map(d => `${d.id} ${d.replaced_by}`);
  // A new one goes first in its day, and only its own project's D-001 is marked as replaced
  assert.deepEqual(seen(decision({ id: 'd4', ref: 'D-003', date: '2026-12-28', replaces: ['D-001'] })),
    ['d3 null', 'd4 null', 'd2 null', 'd1 D-003']);
  // A corrected one stays where it is, and moves with its date
  const corrected = lib.withSaved(list, decision({ date: '2026-12-28', title: 'Drive' }));
  assert.deepEqual(corrected.map(d => d.title), ['Backups go to Drive', 'Backups go to Drive', 'Drive']);
  assert.deepEqual(seen(decision({ date: '2026-12-30' })), ['d1 null', 'd3 null', 'd2 null']);
  assert.equal(list[2].replaced_by, null); // the list it got is left as it was
});

test('a delete between two pages leaves none out', async () => {
  let list = ['a', 'b', 'c', 'd', 'e'].map(id => decision({ id }));
  const found = await lib.allDecisions(async (path) => {
    const offset = Number(new URL(path, 'http://x').searchParams.get('offset') ?? 0);
    const page = { total: list.length, decisions: list.slice(offset, offset + 2) };
    if (list.length === 5) list = list.slice(1); // 'a' is deleted after the first page
    return page;
  });
  assert.deepEqual(found.map(d => d.id), ['b', 'c', 'd', 'e']);
});

test('one logged between two pages is there too', async () => {
  let list = ['b', 'c', 'd', 'e', 'f'].map(id => decision({ id }));
  const found = await lib.allDecisions(async (path) => {
    const offset = Number(new URL(path, 'http://x').searchParams.get('offset') ?? 0);
    const page = { total: list.length, decisions: list.slice(offset, offset + 2) };
    if (list.length === 5) list = [decision({ id: 'a' }), ...list];
    return page;
  });
  assert.deepEqual(found.map(d => d.id), ['a', 'b', 'c', 'd', 'e', 'f']);
});

test('one that was just deleted is out of the list without loading it again', () => {
  const chain = [
    decision({ id: 'd4', ref: 'D-004', replaces: ['D-002', 'D-003'] }),
    decision({ id: 'd2', ref: 'D-002', replaced_by: 'D-004', replaces: ['D-001'] }),
    decision({ replaced_by: 'D-002' }),
  ];
  // What came after it now takes the place of what it had replaced
  assert.deepEqual(lib.withoutDeleted(chain, chain[1]).map(d => [d.id, d.replaced_by, d.replaces]),
    [['d4', null, ['D-001', 'D-003']], ['d1', 'D-004', []]]);
  const list = [
    decision({ id: 'd3', ref: 'D-002', replaced_by: 'D-003', replaces: ['D-001'] }),
    decision({ id: 'd2', project: OLD, replaced_by: 'D-002' }),
    decision({ replaced_by: 'D-002' }),
  ];
  const left = (gone) => lib.withoutDeleted(list, gone).map(d => `${d.id} ${d.replaced_by}`);
  assert.deepEqual(left(list[0]), ['d2 D-002', 'd1 D-003']);
  assert.deepEqual(left({ ...list[0], replaced_by: null }), ['d2 D-002', 'd1 null']);
});

test('a title is shown apart only when it is not how the decision starts', () => {
  assert.equal(lib.hasOwnTitle(decision()), false);
  assert.equal(lib.hasOwnTitle(decision({ title: 'Backups go…', decision_made: 'Backups  go\nto Drive' })), false);
  assert.equal(lib.hasOwnTitle(decision({ title: 'Backups' , decision_made: 'They go to Drive' })), true);
});

test('a day is the same in every time zone', () => {
  assert.equal(lib.dayLabel('2026-12-30'), 'Dec 30, 2026');
  assert.equal(lib.dayLabel('2026-01-01'), 'Jan 1, 2026');
  assert.equal(lib.dayLabel('soon'), 'soon');
});

describe('the form', () => {
  const typed = (extra = {}) => ({ ...lib.emptyForm('p1'), decision_made: ' Backblaze ', rationale: 'Full', ...extra });

  test('a new decision', () => {
    const { body } = lib.bodyOf(typed({ options_considered: 'S3\n\n A NAS ' }), 'D-001');
    assert.deepEqual(body, {
      project_id: 'p1', decision_made: 'Backblaze', rationale: 'Full', title: null, context: null,
      options_considered: ['S3', 'A NAS'], revisit_trigger: null, made_by: null, date: null, instead_of: 'D-001',
    });
    assert.equal(lib.bodyOf(typed()).body.instead_of, null);
    assert.match(lib.bodyOf(typed({ project_id: '' })).error, /project/);
    assert.match(lib.bodyOf(typed({ decision_made: ' ' })).error, /what was decided/);
    assert.match(lib.bodyOf(typed({ rationale: '' })).error, /why/);
  });

  test('a correction sends only what changed', () => {
    const base = lib.formOf(decision({ options_considered: ['A\nNAS', 'S3'] }));
    assert.equal(base.options_considered, 'A NAS\nS3');
    assert.deepEqual(lib.patchOf(base, base), { body: {} });
    assert.deepEqual(lib.patchOf(base, { ...base, rationale: 'It is free ', title: '' }),
      { body: { rationale: 'It is free', title: null } });
    assert.deepEqual(lib.patchOf(base, { ...base, options_considered: '' }), { body: { options_considered: [] } });
    assert.match(lib.patchOf(base, { ...base, date: '' }).error, /date/);
    assert.match(lib.patchOf(base, { ...base, rationale: ' ' }).error, /why/);
  });

  test('the API says what is wrong where it can', () => {
    assert.equal(lib.saveError(409, 'D-001 was already replaced by D-002.'), 'D-001 was already replaced by D-002.');
    assert.equal(lib.saveError(422, null), 'Could not save the decision.');
    assert.equal(lib.saveError(500, 'trace'), 'Could not save the decision.');
    // Without an answer it may be stored: not to be sent again unseen
    for (const status of [null, 502, 504]) assert.match(lib.saveError(status, null), /may be saved/);
    assert.equal(lib.decisionPath('a b'), '/api/decisions/a%20b');
    assert.equal(lib.decisionPath(), '/api/decisions');
  });
});
