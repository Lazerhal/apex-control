// Tests for lib/idea-repo.ts: what the Ideas page says about an idea's repo and project.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/idea-repo.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const lib = compiled.exports;

const request = { key: 'A-7', level: 'L3', approved: false, step: 'scaffold', description: 'x' };
const project = { id: '1', key: 'QUT', name: 'Quote tracker', local_path: '~/repos/quote-tracker', github_repo: null };
const repo = (extra = {}) => ({ idea_ref: 'abc123', state: 'ready', project: null, request: null, failed: null, ...extra });

test('the headline says where the repo stands', () => {
  assert.equal(lib.repoHeadline(repo()), 'None yet.');
  assert.equal(lib.repoHeadline(repo({ request })), '');
  assert.equal(lib.repoHeadline(repo({ state: 'made', project })), 'QUT, in ~/repos/quote-tracker');
  assert.equal(lib.repoHeadline(repo({ project: { ...project, key: null, local_path: null } })), 'Quote tracker');
});

test('a request says what it waits for', () => {
  assert.equal(lib.repoRequestNote(repo()), null);
  assert.match(lib.repoRequestNote(repo({ request })), /^Making it waits for you: approve A-7 .* confirm it with the code/);
  assert.match(lib.repoRequestNote(repo({ request: { ...request, approved: true } })), /^Making it starts within a minute/);
  assert.match(lib.repoRequestNote(repo({ request: { ...request, step: 'github' } })), /^Putting it on GitHub waits/);
});

test('a request that failed says why, until another is under way', () => {
  const failed = { key: 'A-7', said: 'nothing was made: the spec changed.' };
  assert.equal(lib.repoFailedNote(repo()), null);
  assert.equal(lib.repoFailedNote(repo({ failed })), 'A-7: nothing was made: the spec changed.');
  assert.equal(lib.repoHeadline(repo({ failed })), '');
  assert.equal(lib.repoFailedNote(repo({ failed, request })), null);
});

test('after asking it says what comes next', () => {
  assert.match(lib.repoFiledNote({ key: 'A-7', level: 'L3' }), /Approve it on the Approvals page/);
  assert.match(lib.repoFiledNote({ key: 'A-7', level: 'L1' }), /\/promote idea\.scaffold/);
});

test('a changed form is told from the one that was shown', () => {
  const shown = lib.formOf({ name: 'A', key: 'AB', type: 'saas', folder: 'a', files: [], types: [], description: '', guessed_type: true });
  assert.deepEqual(shown, { name: 'A', key: 'AB', type: 'saas', folder: 'a' });
  assert.ok(lib.sameForm(shown, { ...shown, key: ' ab ', name: 'A ' }));
  for (const change of [{ name: 'B' }, { key: 'AC' }, { type: 'product-tool' }, { folder: 'b' }]) {
    assert.ok(!lib.sameForm(shown, { ...shown, ...change }));
  }
});

test('asking sends what was shown, and that it was seen', () => {
  const shown = { name: 'A', key: 'AB', type: 'saas', folder: 'a', files: [], types: [], description: '', contents: 'f1', guessed_type: false };
  assert.deepEqual(lib.askFor(shown), { name: 'A', key: 'AB', type: 'saas', folder: 'a', seen: 'f1' });
  assert.equal(lib.askFor({ ...shown, guessed_type: true }).type, '');
});

test('only a type he chose is sent as chosen', () => {
  const preview = { type: 'saas', guessed_type: true };
  const form = { name: 'A', key: 'AB', type: 'saas', folder: 'a' };
  assert.deepEqual(lib.chosen(preview, form), { ...form, type: '' });
  assert.equal(lib.chosen(preview, { ...form, type: 'product-tool' }).type, 'product-tool');
  assert.equal(lib.chosen({ ...preview, guessed_type: false }, form).type, 'saas');
});

test('a failed step says why', () => {
  assert.equal(lib.repoError(409, 'The project key AB is taken'), 'The project key AB is taken');
  assert.equal(lib.repoError(422, 'A project key is two to five letters'), 'A project key is two to five letters');
  assert.match(lib.repoError(422), /refused one of the values/);
  assert.match(lib.repoError(403, 'x'), /Only you/);
  assert.match(lib.repoError(404), /gone/);
  assert.match(lib.repoError(null), /Try again/);
});
