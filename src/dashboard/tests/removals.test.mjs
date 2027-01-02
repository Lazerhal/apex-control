// Tests for lib/removals.ts: what the Projects pages say about taking a project out of APEX and back.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/removals.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const lib = compiled.exports;

const project = {
  id: '1', apex_id: 'APEX-SAAS-202701-AAAA', key: 'QTR', name: 'Quote tracker', type: 'saas', stage: 'planning',
  local_path: '~/repos/quote-tracker', github_repo: 'https://github.com/x/quotes', removed_at: new Date(2027, 0, 2, 12).toISOString(), in_the_way: null,
};

test('a request says what it waits for', () => {
  const removal = request => ({ description: 'x', why_not: null, request });
  assert.equal(lib.removalNote(removal(null)), null);
  assert.match(lib.removalNote(removal({ key: 'A-7', approved: false })), /^A-7 waits for you: approve it .* confirm it with the code/);
  assert.match(lib.removalNote(removal({ key: 'A-7', approved: true })), /^A-7 is approved: .* within a minute/);
});

test('a removed project says when, and what of it is still there', () => {
  assert.equal(lib.removedLine(project), 'Removed Jan 2, 2027 · it was in planning · ~/repos/quote-tracker · github.com/x/quotes');
  assert.equal(lib.removedLine({ ...project, local_path: null, github_repo: null }), 'Removed Jan 2, 2027 · it was in planning');
});

test('one that is back says so, and names an idea that stayed behind', () => {
  const back = { id: '1', key: 'QTR', name: 'Quote tracker', stage: 'planning', ideas_left: [] };
  assert.equal(lib.restoredNote(back), 'Quote tracker (QTR) is back, as it was.');
  assert.match(lib.restoredNote({ ...back, key: null, ideas_left: ['3fa2c1'] }), /^Quote tracker is back, as it was\. The idea it came from \(3fa2c1\)/);
});

test('a failed step says why', () => {
  assert.equal(lib.removalError(409, 'QTR is New one’s key now'), 'QTR is New one’s key now');
  assert.match(lib.removalError(403, 'x'), /Only you can/);
  assert.match(lib.removalError(404), /Refresh/);
  assert.match(lib.removalError(null), /Try again/);
});
