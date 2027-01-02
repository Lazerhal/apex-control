// Tests for lib/ventures.ts: the business roles and their drafts on the Ventures page.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/ventures.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const lib = compiled.exports;
const python = readFileSync(new URL('../../ventures/drafts.py', import.meta.url), 'utf8');

const draft = (extra = {}) => ({
  id: '0b0e3c1a-0000-4000-8000-000000000001', key: 'A-7', state: 'waiting', level: 'L2', role: 'cmo',
  role_name: 'CMO', kind: 'post', kind_name: 'Social post', project_key: 'GGD', subject: null, text: 'Have a look', version: 1, ...extra,
});
const role = (extra = {}) => ({ id: 'cmo', name: 'CMO', requests: [], ...extra });

test('every state the API knows has a label, a color and a place on the page', () => {
  const states = python.match(/State = Literal\[(.+)\]/)[1].match(/\w+/g);
  assert.deepEqual(Object.keys(lib.STATE_LABELS), states);
  assert.deepEqual(Object.keys(lib.STATE_COLORS), states);
  assert.deepEqual(lib.SECTIONS.flatMap(s => s.states), states);
});

test('the limits are the API\'s', () => {
  assert.match(python, new RegExp(`MAX_TEXT = ${lib.TEXT_MAX.toLocaleString('en-US').replace(',', '_')}\\n`));
  assert.match(python, new RegExp(`MAX_SUBJECT = ${lib.SUBJECT_MAX}\\n`));
});

test('drafts are picked by state and role', () => {
  const all = [draft(), draft({ state: 'ready' }), draft({ role: 'cro' })];
  assert.equal(lib.draftsIn(all, ['waiting'], null).length, 2);
  assert.deepEqual(lib.draftsIn(all, ['waiting'], 'cmo'), [all[0]]);
});

test('a role\'s card says what waits', () => {
  assert.equal(lib.waitingLine(role(), []), 'Nothing waits for you');
  assert.equal(lib.waitingLine(role(), [draft(), draft({ state: 'ready' }), draft({ role: 'cro' })]), '1 draft waiting for you');
  assert.equal(lib.waitingLine(role({ requests: [{}, {}] }), [draft(), draft()]), '2 drafts and 2 approvals waiting for you');
});

test('a draft has a name, with its project when it has one', () => {
  assert.equal(lib.draftName(draft()), 'CMO: Social post for GGD');
  assert.equal(lib.draftName(draft({ project_key: null })), 'CMO: Social post');
});

test('he sends a newsletter and posts the rest', () => {
  assert.equal(lib.postedLabel(draft({ kind: 'newsletter' })), 'I’ve sent it');
  assert.equal(lib.postedLabel(draft()), 'I’ve posted it');
});

test('the words and the subject are copied apart', () => {
  const email = draft({ subject: 'Hello', text: 'Hi,\n\nHave a look' });
  assert.equal(lib.copyValue(email, 'subject'), 'Hello');
  assert.equal(lib.copyValue(email, 'text'), 'Hi,\n\nHave a look');
  assert.equal(lib.copyValue(draft(), 'subject'), '');
});

describe('a draft that is edited', () => {
  test('is checked before it is sent, in characters as Python counts them', () => {
    assert.equal(lib.editError(lib.editOf(draft())), null);
    assert.equal(lib.editError({ text: ' \n', subject: null, base: 1 }), 'The draft is empty.');
    assert.equal(lib.editError({ text: '🙂'.repeat(lib.TEXT_MAX), subject: null, base: 1 }), null);
    assert.match(lib.editError({ text: 'x'.repeat(lib.TEXT_MAX + 1), subject: null, base: 1 }), /8,000 characters: it has 8,001/);
    assert.equal(lib.editError({ text: 'x', subject: ' ', base: 1 }), 'The subject is empty.');
    assert.match(lib.editError({ text: 'x', subject: 'x'.repeat(201), base: 1 }), /200 characters/);
  });
  test('sends a subject only when it has one', () => {
    assert.deepEqual(lib.editBody({ text: ' new ', subject: null, base: 2 }), { text: 'new', base: 2 });
    assert.deepEqual(lib.editBody({ text: 'new', subject: ' S ', base: 2 }), { text: 'new', subject: 'S', base: 2 });
  });
});

describe('a step', () => {
  test('goes to the draft or to its approval request, by id', () => {
    const at = '0b0e3c1a-0000-4000-8000-000000000001';
    assert.deepEqual(lib.stepCall(draft(), 'change'), { path: `/api/ventures/drafts/${at}`, method: 'PATCH' });
    assert.deepEqual(lib.stepCall(draft(), 'approve'), { path: `/api/approvals/${at}/approve`, method: 'POST' });
    assert.deepEqual(lib.stepCall(draft(), 'mark as posted'), { path: `/api/approvals/${at}/outcome`, method: 'POST' });
  });
  test('marks as posted only what is approved, and not at L1', () => {
    assert.equal(lib.canMarkPosted(draft()), false);
    assert.equal(lib.canMarkPosted(draft({ state: 'ready' })), true);
    assert.equal(lib.canMarkPosted(draft({ state: 'ready', level: 'L1' })), false);
    const letter = { state: 'ready', kind: 'newsletter' };
    assert.equal(lib.canMarkPosted(draft(letter)), false);
    assert.equal(lib.canMarkPosted(draft({ ...letter, handed: { words: null, url: null, problem: 'Not there' } })), true);
  });
  test('that fails says why', () => {
    assert.match(lib.stepError('A-7', 'approve', null), /^No answer came back/);
    assert.match(lib.stepError('A-7', 'approve', 403), /^Only you can approve A-7/);
    assert.equal(lib.stepError('A-7', 'change', 409, 'A-7 was changed'), 'A-7 was changed');
    assert.equal(lib.stepError('A-7', 'reject', 500), 'Could not reject A-7. Try again.');
  });
});
