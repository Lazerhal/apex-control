// Tests for lib/idea-spec.ts: what the Ideas page says about an idea's build spec.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/idea-spec.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const lib = compiled.exports;

const now = { number: 2, by: 'model', at: '2026-12-31T05:00:00+00:00', comment: 'make it smaller', text: '## Problem\nx' };
const spec = (extra = {}) => ({
  idea_ref: 'abc123', idea_status: 'spec_ready', state: 'ready', closed: false, now, missing: [],
  approved_at: null, earlier: [], request: null, ...extra,
});

test('the headline says where the spec stands', () => {
  assert.equal(lib.specHeadline(spec()), 'version 2, waits for your approval');
  assert.equal(lib.specHeadline(spec({ state: 'approved' })), 'version 2, approved by you');
  assert.equal(lib.specHeadline(spec({ closed: true })), 'version 2');
  assert.equal(lib.specHeadline(spec({ state: 'none', now: null })), 'None yet.');
  assert.equal(lib.specHeadline(spec({ state: 'none', now: null, closed: true })), 'None was written.');
});

test('sections with nothing under them are named while something can be done about it', () => {
  assert.equal(lib.missingNote(spec()), null);
  assert.match(lib.missingNote(spec({ missing: ['Problem', 'Open questions'] })), /under: Problem, Open questions\./);
  assert.equal(lib.missingNote(spec({ missing: ['Problem'], closed: true })), null);
});

test('a draft that was asked for says whom it waits for', () => {
  const request = { key: 'A-7', level: 'L2', approved: false, comment: null };
  assert.equal(lib.requestNote(spec()), null);
  assert.match(lib.requestNote(spec({ now: null, request })), /^A draft was asked for: A-7 waits for your OK/);
  assert.match(lib.requestNote(spec({ request: { ...request, approved: true, comment: 'shorter' } })), /^Another draft is on its way \(“shorter”\)/);
});

test('a filed request says what comes next, also at L1', () => {
  const filed = { key: 'A-7', level: 'L2', status: 'pending' };
  assert.match(lib.filedNote(filed), /Approve it on the Approvals page/);
  assert.match(lib.filedNote({ ...filed, level: 'L4', status: 'approved' }), /is approved/);
  assert.match(lib.filedNote({ ...filed, level: 'L1' }), /\/promote idea\.to_spec/);
});

test('a version says who wrote it and why', () => {
  assert.equal(lib.versionLine(now), 'Version 2, by the local model, after “make it smaller”');
  assert.equal(lib.versionLine({ ...now, by: 'hunter', comment: null }), 'Version 2, in your words');
});

describe('an edited spec', () => {
  test('is checked before it is sent, in characters as Python counts them', () => {
    assert.equal(lib.specFormError(' \n'), 'The spec is empty.');
    assert.equal(lib.specFormError('🙂'.repeat(lib.SPEC_MAX)), null);
    assert.match(lib.specFormError('x'.repeat(lib.SPEC_MAX + 1)), /20,000 characters: it has 20,001/);
  });
  test('has the same limits as the API', () => {
    const python = readFileSync(new URL('../../idea_spec.py', import.meta.url), 'utf8');
    assert.match(python, new RegExp(`MAX_SPEC_CHARS = ${lib.SPEC_MAX.toLocaleString('en-US').replace(',', '_')}\\n`));
    assert.match(python, new RegExp(`MAX_COMMENT_CHARS = ${lib.COMMENT_MAX.toLocaleString('en-US').replace(',', '_')}\\n`));
  });
  test('that is refused says why', () => {
    assert.equal(lib.specError(409, 'abc123: version 1 isn’t the newest'), 'abc123: version 1 isn’t the newest');
    assert.match(lib.specError(403), /Only you/);
    assert.match(lib.specError(500), /Try again/);
    // It may have been stored all the same
    assert.match(lib.specError(null), /^No answer came back, so it may have worked\. Refresh/);
  });
});
