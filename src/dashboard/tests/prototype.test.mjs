// Tests for lib/prototype.ts: what the Projects page says about a new build's scorecard.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/prototype.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const source = readFileSync(modulePath, 'utf8');
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const lib = compiled.exports;

const python = name => readFileSync(fileURLToPath(new URL(`../../${name}`, import.meta.url)), 'utf8');
const line = (extra = {}) => ({
  id: 'quality', name: 'Quality', about: 'a', value: 8, by: 'apex', counts: true, reason: 'r',
  evidence: [], worked_out: 8, own_reason: '', ...extra,
});
const project = { id: '1', apex_id: 'APEX-SAAS-1', key: 'SHP', name: 'Shop' };
const build = (extra = {}) => ({
  project, stage: 'live', started: '2026-12-01', days: 30, looked: null, result: 'mixed', score: 60,
  low: 60, high: 60, summary: 's', went_well: null, holds_back: null, next_step: 'n', lines: [], ...extra,
});

describe('matches the API', () => {
  const router = python('api/routers/prototype_scores.py');
  const rules = python('prototype_rules.py');
  const fields = (name) => {
    const body = new RegExp(`class ${name}\\(BaseModel\\):([\\s\\S]*?)\\n\\n\\n`).exec(router)[1];
    return [...body.matchAll(/^ {4}(\w+): /gm)].map(m => m[1]).sort();
  };
  const inType = (name) => {
    const body = new RegExp(`export type ${name} = {([\\s\\S]*?)\\n};`).exec(source)[1];
    return [...body.matchAll(/^ {2}(\w+)\??: /gm)].map(m => m[1]).sort();
  };
  test('the fields are the same', () => {
    assert.deepEqual(inType('PrototypeLine'), fields('PrototypeLine'));
    assert.deepEqual(inType('PrototypeScore'), fields('PrototypeScore'));
    assert.deepEqual(inType('PrototypeScores'), fields('PrototypeScoresResponse'));
  });
  test('every result has a color, and the reason the same limit', () => {
    const results = /^WELL, MIXED, WEAK, TOO_LITTLE = (.*)$/m.exec(rules)[1].match(/"[^"]+"/g).map(s => s.slice(1, -1));
    assert.deepEqual(Object.keys(lib.RESULT_COLORS).sort(), results.sort());
    assert.equal(lib.REASON_MAX, Number(/^MAX_REASON = (\d+)$/m.exec(rules)[1]));
  });
});

describe('a line', () => {
  test('says its value, or that it is not known', () => {
    assert.equal(lib.lineShort(line()), 'Quality 8');
    assert.equal(lib.lineShort(line({ value: null, by: null })), 'Quality ?');
  });
  test('says who its value is from', () => {
    assert.equal(lib.valueFrom(line()), 'worked out');
    assert.equal(lib.valueFrom(line({ value: null, by: null })), 'not known');
    assert.equal(lib.valueFrom(line({ value: null, by: null, counts: false })), 'doesn’t count');
    assert.equal(lib.valueFrom(line({ by: 'hunter', value: 3 })), 'yours, APEX says 8');
    assert.equal(lib.valueFrom(line({ by: 'hunter', worked_out: null })), 'yours');
  });
});

describe('a build', () => {
  test('says how old it is', () => {
    assert.equal(lib.ageLine(build()), 'first commit 30 days ago');
    assert.equal(lib.ageLine(build({ days: 1 })), 'first commit 1 day ago');
    assert.equal(lib.ageLine(build({ days: 0 })), 'first commit today');
  });
  test('shows only the sentences the model has', () => {
    assert.deepEqual(lib.modelWords(build()), []);
    assert.deepEqual(lib.modelWords(build({ went_well: 'a.', holds_back: 'b.' })), ['a.', 'b.']);
    assert.deepEqual(lib.modelWords(build({ holds_back: 'b.' })), ['b.']);
  });
  test('names the projects APEX can’t tell about', () => {
    const scores = { at: '', new_days: 90, builds: [], unsure: [] };
    assert.equal(lib.unsureLine(scores), null);
    const unsure = [{ project, why: 'it has no checkout on this PC' }, { project: { ...project, key: null }, why: 'x' }];
    assert.equal(lib.unsureLine({ ...scores, unsure }),
      'APEX can’t tell whether these are new: SHP (it has no checkout on this PC), Shop (x).');
  });
});

describe('a change', () => {
  test('is trimmed and cut to what the API takes', () => {
    assert.deepEqual(lib.ownValuePayload(7, '  why '), { value: 7, reason: 'why' });
    assert.equal(lib.ownValuePayload(7, 'x'.repeat(400)).reason.length, 300);
  });
  test('that failed says why', () => {
    assert.match(lib.prototypeError(403), /Only you/);
    assert.match(lib.prototypeError(404), /gone/);
    assert.match(lib.prototypeError(null), /Try again/);
  });
});
