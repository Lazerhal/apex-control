// Tests for lib/idea-score.ts: what the Ideas page says about an idea's score.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/idea-score.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const lib = compiled.exports;

const score = (extra = {}) => ({
  idea_ref: 'abc123', state: 'scored', total: 64, recommendation: 'build now', low: 64, high: 64,
  explanation: '64 of 100: build now.', next_step: null, factors: [], waiting: false, asked: false, questions_open: false, decided: false, problem: null,
  scored_at: null, ...extra,
});
const factor = (extra = {}) => ({
  id: 'monetization', name: 'Monetization likelihood', weight: 15, value: 7, points: 10.5, by: 'model',
  reason: 'r', quote: 'q', suggested: null, suggested_reason: null, best: 'b', worst: 'w', ask: 'a', ...extra,
});

describe('scoreHeadline', () => {
  test('is the explanation, or says there is no score', () => {
    assert.equal(lib.scoreHeadline(score()), '64 of 100: build now.');
    assert.equal(lib.scoreHeadline(score({ explanation: null, waiting: true })), 'Not scored yet.');
    assert.equal(lib.scoreHeadline(score({ explanation: null })), 'Not scored.');
  });
});

describe('scoreNote', () => {
  test('nothing when the score is all there is to say', () => {
    assert.equal(lib.scoreNote(score()), null);
  });
  test('says why the last try failed, and that it waits', () => {
    assert.equal(lib.scoreNote(score({ problem: 'local timed out.' })), 'The last try gave no score: local timed out.');
    const both = lib.scoreNote(score({ problem: 'local timed out', waiting: true }));
    assert.match(both, /timed out\. It waits for the local model/);
    const asking = { waiting: true, questions_open: true };
    assert.match(lib.scoreNote(score(asking)), /^Austin is asking about it/);
    assert.match(lib.scoreNote(score({ ...asking, asked: true })), /^It waits for the local model/);
  });
});

describe('a factor', () => {
  test('says whose value counts', () => {
    assert.equal(lib.valueFrom(factor()), 'local model');
    assert.equal(lib.valueFrom(factor({ by: 'hunter', suggested: 4 })), 'yours, the model said 4');
    assert.equal(lib.valueFrom(factor({ by: 'hunter' })), 'yours');
    assert.equal(lib.valueFrom(factor({ by: null, value: null })), 'not known');
  });
  test('shows its points of its weight', () => {
    assert.equal(lib.factorPoints(factor()), '10.5 of 15');
    assert.equal(lib.factorPoints(factor({ points: 7.0000001, weight: 10 })), '7 of 10');
  });
});

describe('changes', () => {
  test('trims and cuts the reason, whole characters only', () => {
    assert.deepEqual(lib.ownValuePayload(8, '  mine '), { value: 8, reason: 'mine' });
    assert.equal(Array.from(lib.ownValuePayload(8, '🙂'.repeat(400)).reason).length, lib.REASON_MAX);
  });
  test('says what went wrong', () => {
    assert.match(lib.scoreError(403), /Only you/);
    assert.equal(lib.scoreError(409, 'It is killed: it isn’t scored again'), 'It is killed: it isn’t scored again');
    assert.match(lib.scoreError(404), /gone/);
    assert.match(lib.scoreError(null), /Try again/);
  });
});

describe('which answer the list shows', () => {
  test('an older change answered late does not replace a newer one', () => {
    const order = lib.scoreOrder();
    const first = order.change('a');
    const second = order.change('a');
    assert.equal(second(), true);
    assert.equal(first(), false);
  });
  test('answers in order all count, and ideas do not mix', () => {
    const order = lib.scoreOrder();
    const first = order.change('a');
    const other = order.change('b');
    const second = order.change('a');
    assert.deepEqual([first(), second(), other()], [true, true, true]);
  });
  test('a load that began before a change was shown does not count', () => {
    const order = lib.scoreOrder();
    const change = order.change('a');
    const load = order.load('a');
    assert.equal(load(), true);
    assert.equal(change(), true);
    assert.equal(load(), false);
    assert.equal(order.load('a')(), true);
  });
});
