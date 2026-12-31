// Tests for lib/friction.ts: the Friction log section of the Findings page.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/friction.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const friction = compiled.exports;

const python = path => readFileSync(fileURLToPath(new URL(`../../${path}`, import.meta.url)), 'utf8');
const pyStrings = (text, name) => {
  const found = text.match(new RegExp(`^${name} = \\(([^)]*)\\)`, 'm'));
  assert.ok(found, `${name} not found`);
  return Array.from(found[1].matchAll(/"([^"]+)"/g), m => m[1]);
};

const item = (extra = {}) => ({
  ref: '3fa2c1000000', source: 'report', kind: 'annoyance', severity: 'medium', title: 'Slow deploys',
  detail: null, project: { id: 'p1', apex_id: 'SAAS-001', key: 'APX', name: 'APEX' }, times: 1, days: 1,
  first_at: null, last_at: null, status: 'open', came_back: false, said: [], close_in: null, ...extra,
});

describe('the lists', () => {
  test('match src/friction.py and its schemas', () => {
    assert.deepEqual(friction.KINDS, pyStrings(python('friction.py'), 'KINDS'));
    assert.deepEqual(friction.STATUSES, pyStrings(python('friction.py'), 'STATUSES'));
    const max = python('api/friction_schemas.py').match(/^MAX_SAID = (\d+)$/m);
    assert.equal(friction.TEXT_MAX, Number(max[1]));
  });
  test('have a label for each kind', () => {
    for (const kind of friction.KINDS) assert.notEqual(friction.KIND_LABELS[kind], undefined);
    assert.equal(friction.kindLabel('other'), 'other');
  });
});

describe('frictionPath', () => {
  test('always leaves the findings to the list above, and the rest as asked', () => {
    assert.equal(friction.frictionPath({ label: 'all' }), '/api/friction?include_findings=false');
    assert.equal(friction.frictionPath({ includeClosed: true, label: 'APX' }),
      '/api/friction?include_findings=false&include_closed=true&project=APX');
    assert.equal(friction.frictionPath({ includeParked: true, label: 'all' }),
      '/api/friction?include_findings=false&include_parked=true');
  });
  test('names a project without a key by its APEX id', () => {
    assert.equal(friction.frictionPath({ label: 'APEX-SAAS-202612-1A2B' }),
      '/api/friction?include_findings=false&project=APEX-SAAS-202612-1A2B');
  });
});

describe('an item', () => {
  test('is named by its project key, its APEX id, or APEX', () => {
    assert.equal(friction.frictionProject(item()), 'APX');
    assert.equal(friction.frictionProject(item({ project: { ...item().project, key: null } })), 'SAAS-001');
    assert.equal(friction.frictionProject(item({ project: null })), 'APEX');
  });
  test('says how often it came up', () => {
    assert.equal(friction.frictionCount(item()), 'you said it once');
    assert.equal(friction.frictionCount(item({ times: 3, days: 2 })), 'you said it 3 times on 2 days');
    assert.equal(friction.frictionCount(item({ source: 'event', times: 12, days: 1 })), '12 times');
    assert.equal(friction.frictionCount(item({ source: 'issue', times: null, days: null })), 'known issue');
    assert.equal(friction.frictionCount(item({ source: 'finding', times: null, days: null })), 'open');
  });
  test('has the buttons that change it, and none when it is closed elsewhere', () => {
    assert.deepEqual(friction.frictionActions(item()).map(a => a.status), ['fixed', 'ignored']);
    assert.deepEqual(friction.frictionActions(item({ status: 'fixed' })).map(a => a.status), ['open']);
    assert.deepEqual(friction.frictionActions(item({ status: 'ignored' })).map(a => a.status), ['open']);
    assert.deepEqual(friction.frictionActions(item({ close_in: 'docs' })), []);
    assert.equal(friction.closeHint(item()), null);
    assert.match(friction.closeHint(item({ close_in: 'docs' })), /known-issues/);
    assert.match(friction.closeHint(item({ close_in: 'findings' })), /findings above/);
  });
});

describe('the form', () => {
  const form = { project: 'APX', text: ' Slow deploys \n', kind: 'bug' };
  test('needs a project and a text of a fair length', () => {
    assert.equal(friction.frictionFormError(form), null);
    assert.match(friction.frictionFormError({ ...form, project: '' }), /project/);
    assert.match(friction.frictionFormError({ ...form, text: ' \n' }), /Say what/);
    const exact = '🙂'.repeat(friction.TEXT_MAX);
    assert.equal(friction.frictionFormError({ ...form, text: exact }), null);
    assert.match(friction.frictionFormError({ ...form, text: exact + 'a' }), /1000/);
  });
  test('sends the text trimmed, from the dashboard', () => {
    assert.deepEqual(friction.frictionPayload(form),
      { project: 'APX', text: 'Slow deploys', kind: 'bug', source: 'dashboard' });
  });
  test('says whether it is new or counted for an older one', () => {
    assert.equal(friction.loggedMessage({ counted: false, item: item() }), 'Logged: Slow deploys');
    assert.equal(friction.loggedMessage({ counted: true, item: item({ times: 3 }) }),
      'Counted for "Slow deploys", 3 times now.');
    assert.match(friction.loggedMessage({ counted: true, item: item({ times: 1 }) }), /1 time now/);
  });
  test('can undo that for the very report it was, and nothing for a new item', () => {
    const answer = { counted: true, note_id: '9ab01234-0000-4000-8000-000000000000', item: item() };
    assert.equal(friction.splitPath(answer),
      '/api/friction/3fa2c1000000/split?note=9ab01234-0000-4000-8000-000000000000');
    assert.equal(friction.splitPath({ ...answer, counted: false }), null);
  });
  test('offers the undo again when it failed, unless there is nothing left to undo', () => {
    const undo = '/api/friction/3fa2c1000000/split?note=9ab012';
    for (const status of [null, 429, 500]) assert.equal(friction.splitAgain(undo, status), undo);
    for (const status of [404, 409]) assert.equal(friction.splitAgain(undo, status), null);
  });
});

test('frictionError passes on the API’s own words only where they help', () => {
  assert.equal(friction.frictionError('mark it', 409, 'This one is a finding'), 'This one is a finding');
  assert.equal(friction.frictionError('mark it', 404, null), 'Could not mark it. Try again.');
  // It may have been stored: sent again, it would count twice
  for (const status of [null, 500, 502]) {
    assert.equal(friction.frictionError('log it', status, 'Traceback'),
      'Could not log it, or its answer got lost. Check the list before you try again.');
  }
  assert.match(friction.frictionError('log it', 422, null), /refused/);
  assert.match(friction.frictionError('log it', 429, null), /Too many/);
});
