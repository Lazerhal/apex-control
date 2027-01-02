// Tests for lib/idea-gates.ts: where the Ideas page says an idea stands.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/idea-gates.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const lib = compiled.exports;


const gate = (extra = {}) => ({
  idea_id: '1', ref: 'abc123', title: 'Winch', status: 'new', score_total: null, recommendation: null, stage: 'idea',
  waits_for: 'you', now: 'Yours to decide.', next: null, request: null, url: null, can: ['backlog', 'drop'], ...extra,
});

test('what waits for him stands out, and is counted', () => {
  const gates = lib.byIdea([gate(), gate({ idea_id: '2', waits_for: 'apex' }), gate({ idea_id: '3', waits_for: null, stage: 'built' })]);
  assert.equal(lib.waitingForYou(gates), 1);
  assert.equal(lib.waitingForYou({}), 0);
  assert.equal(gates['2'].waits_for, 'apex');
  assert.equal(new Set(Object.values(gates).map(lib.gateColor)).size, 3);
});

test('an idea gets the status it has by now, and nothing else of it changes', () => {
  const ideas = [{ id: '1', status: 'new', title: 'Winch' }, { id: '2', status: 'backlog', title: 'Rack' }, { id: '3', status: 'new', title: 'Just added' }];
  const gates = lib.byIdea([gate({ status: 'spec_approved', title: 'Other' }), gate({ idea_id: '2', status: 'backlog' })]);
  const now = lib.withStatuses(ideas, gates);
  assert.deepEqual(now, [{ id: '1', status: 'spec_approved', title: 'Winch' }, ideas[1], ideas[2]]);
  assert.equal(now[1], ideas[1]);
  assert.equal(ideas[0].status, 'new');
  // Nothing moved: the same list, so the page doesn't look again for it
  assert.equal(lib.withStatuses(now, gates), now);
  assert.equal(lib.withStatuses(ideas, {}), ideas);
});

test('every step the API can name has a label', () => {
  for (const step of ['backlog', 'drop', 'resume', 'start']) assert.ok(lib.STEP_LABELS[step]);
});

test('only an address on GitHub becomes a link', () => {
  assert.equal(lib.pullRequest(gate()), null);
  assert.equal(lib.pullRequest(gate({ url: 'https://github.com/a/b/pull/1' })), 'https://github.com/a/b/pull/1');
  for (const url of ['javascript:alert(1)', 'https://github.com.example.com/a', 'http://github.com/a']) {
    assert.equal(lib.pullRequest(gate({ url })), null);
  }
});

test('what a step that failed says', () => {
  assert.match(lib.gateError(403), /owner/);
  assert.equal(lib.gateError(409, 'abc123 is a project now'), 'abc123 is a project now');
  assert.match(lib.gateError(404), /gone/);
  assert.match(lib.gateError(422), /Try again/);
  for (const unclear of [null, 500, 502]) assert.match(lib.gateError(unclear), /may have worked/);
  assert.match(lib.startedNote({ key: 'A-9' }), /^A-9 is filed/);
});
