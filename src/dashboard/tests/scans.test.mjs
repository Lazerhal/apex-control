// Tests for lib/scans.ts: what the Scout page says of a scan.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/scans.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const { day, failureLines, link, promotion, proof, scanTarget, schedule, shownScans, startError, summary } = compiled.exports;

const scan = over => ({ kind: 'growth', project: 'DCL', result: 'good', places: [], rivals: [], changes: [], compared_with: null, ...over });
const claim = over => ({ quote: 'q', url: 'https://a.example', page: 'A', read_on: '2027-01-01', published_on: null, whole: true, ...over });

test('a claim says when it was read, and how', () => {
  assert.equal(proof(claim()), 'read Jan 1, 2027');
  assert.equal(proof(claim({ whole: false, published_on: '2026-03-09' })), 'as a search showed it, Jan 1, 2027, page from Mar 9, 2026');
  assert.equal(day('not a day'), 'not a day');
});

test('only web addresses are linked', () => {
  assert.equal(link('https://a.example/x'), 'https://a.example/x');
  assert.equal(link('javascript:alert(1)'), null);
  assert.equal(link(null), null);
});

test('a summary says how much, what changed and whether it is thin', () => {
  assert.equal(summary(scan({ places: [{}, {}] })), '2 places');
  assert.equal(summary(scan({ places: [{}], result: 'thin' })), '1 place, thin result');
  assert.equal(summary(scan({ result: 'nothing' })), '0 places, nothing found');
  assert.equal(summary(scan({ kind: 'competitors', rivals: [{}] })), '1 competitor, first scan');
  assert.equal(summary(scan({ kind: 'competitors', rivals: [{}, {}], compared_with: '2026-12-02' })), '2 competitors, no changes since Dec 2, 2026');
  assert.equal(summary(scan({ kind: 'competitors', rivals: [{}, {}], changes: [{}], compared_with: '2026-12-02' })), '2 competitors, 1 change since Dec 2, 2026');
});

test('scans are shown by project, places first', () => {
  const page = { latest: [scan({ project: 'GGD', kind: 'competitors' }), scan({ project: 'DCL', kind: 'competitors' }), scan({ project: 'GGD' })] };
  assert.deepEqual(shownScans(page, 'all').map(s => `${s.project} ${s.kind}`), ['DCL competitors', 'GGD growth', 'GGD competitors']);
  assert.equal(shownScans(page, 'DCL').length, 1);
});

test('what is scanned by itself and what only when asked', () => {
  const project = (key, by_itself, why_not = null) => ({ key, name: key, by_itself, why_not });
  const page = { on: true, every_days: 30, projects: [project('DCL', true), project('GGD', true), project('VLF', false), project('NEW', false, 'x')] };
  assert.equal(schedule(page), 'Done again every 30 days by itself: DCL, GGD. Only when asked: VLF.');
  assert.equal(schedule({ ...page, projects: [project('VLF', false)] }), 'Only when asked: VLF.');
  assert.equal(schedule({ ...page, projects: [] }), '');
  assert.match(schedule({ ...page, on: false }), /only when asked/);
});

test('the buttons scan the project the page shows, or the one chosen', () => {
  assert.equal(scanTarget(['DCL', 'GGD'], '', 'all'), 'DCL');
  assert.equal(scanTarget(['DCL', 'GGD'], '', 'GGD'), 'GGD');
  assert.equal(scanTarget(['DCL', 'GGD'], 'DCL', 'GGD'), 'DCL');
  assert.equal(scanTarget(['DCL', 'GGD'], '', 'NEW'), '');
  assert.equal(scanTarget([], '', 'all'), '');
});

test('failures and refusals have words', () => {
  const page = { failures: [{ project: 'DCL', kind: 'growth', at: '', error: 'the searches found nothing' }] };
  assert.deepEqual(failureLines(page, 'all'), ['The last growth scan of DCL gave nothing: the searches found nothing.']);
  assert.deepEqual(failureLines(page, 'GGD'), []);
  assert.equal(startError(409, 'Scout does one scan at a time'), 'Scout does one scan at a time');
  assert.match(startError(null, null), /Could not reach APEX/);
  assert.equal(promotion({ promotion: 'odd' }).label, 'no clear rules found');
});
