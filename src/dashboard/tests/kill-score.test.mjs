// Tests for lib/kill-score.ts: the kill scores on the Reports page.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/kill-score.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const kill = compiled.exports;

const rules = readFileSync(fileURLToPath(new URL('../../kill_rules.py', import.meta.url)), 'utf8');
const pyTuple = (name) => [...rules.match(new RegExp(`^${name}\\s*=\\s*\\(([^)]*)\\)`, 'm'))[1]
  .matchAll(/"([^"]+)"/g)].map(m => m[1]);

const score = (verdict, value, extra = {}) => ({
  project: { id: verdict, apex_id: 'SAAS-001', key: 'ONE', name: 'One' }, stage: 'live', verdict,
  score: value, summary: 'Because', parts: [], missing: [], finding: null, ...extra,
});
const scores = (...projects) => ({ at: '2026-12-31T00:00:00Z', flag_at: 50, retire_at: 75, projects, decided: [] });

describe('matches the API', () => {
  test('every verdict of src/kill_rules.py has its words', () => {
    assert.deepEqual(Object.keys(kill.VERDICT_LABELS).sort(), pyTuple('VERDICTS').sort());
    assert.deepEqual([...kill.FLAGGED], pyTuple('FLAGGED'));
    assert.equal(kill.verdictLabel('pause'), 'consider pausing');
    assert.equal(kill.verdictLabel('something-new'), 'something-new');
  });
});

describe('parts', () => {
  const part = { id: 'work', state: 'judged', points: 26, weight: 35, reason: 'Idle', evidence: [] };
  test('points, or why there are none', () => {
    assert.equal(kill.partPoints(part), '26 of 35');
    assert.equal(kill.partPoints({ ...part, points: 12.5 }), '12.5 of 35');
    assert.equal(kill.partPoints({ ...part, state: 'unknown', points: 0 }), 'not known');
    assert.equal(kill.partPoints({ ...part, state: 'left-out', points: 0 }), 'not counted');
  });
});

describe('headline', () => {
  test('says how many are flagged, and how many cannot be judged', () => {
    assert.equal(kill.killHeadline(scores()), 'No projects to score.');
    assert.equal(kill.killHeadline(scores(score('new', null))), 'No project can be judged yet.');
    assert.equal(kill.killHeadline(scores(score('keep', 3))), '1 project scored: none worth a decision.');
    assert.equal(kill.killHeadline(scores(score('pause', 60), score('keep', 3), score('too-little-data', null))),
      '2 projects scored: 1 worth a decision. 1 can\'t be judged yet.');
  });
});

describe('a finding you answered', () => {
  const finding = { id: 'f', status: 'rejected', answered_at: '2026-12-31T03:00:00Z' };
  test('names the day it was for you', () => {
    const on = (timeZone) => kill.answeredLine(score('pause', 60, { finding }), timeZone);
    assert.match(on('America/Chicago'), /marked its finding rejected on Dec 30, 2026/);
    assert.match(on('UTC'), /rejected on Dec 31, 2026/);
  });
  test('is said only for a project that is still flagged', () => {
    assert.notEqual(kill.answeredLine(score('pause', 60, { finding })), null);
    assert.equal(kill.answeredLine(score('keep', 10, { finding })), null);
    assert.equal(kill.answeredLine(score('pause', 60, { finding: { ...finding, answered_at: null } })), null);
    assert.equal(kill.answeredLine(score('pause', 60)), null);
  });
});
