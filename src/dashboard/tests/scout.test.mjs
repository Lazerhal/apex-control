// Tests for lib/scout.ts: the Scout page's query, answer links and error handling.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/scout.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const scout = compiled.exports;

const report = (extra = {}) => ({
  id: 'r1', created_at: '2026-12-24T00:00:00Z', question: 'What is SearXNG?', project: null,
  sensitive: false, provider_used: 'nvidia', model: 'm', answer_preview: 'A metasearch engine [1].',
  source_count: 1, fallback_reason: null, requested_by: 'hunter', latency_ms: 1500, ...extra,
});

describe('reportsQuery', () => {
  test('leaves out what is not set and caps the limit', () => {
    assert.equal(scout.reportsQuery({}), '');
    assert.equal(scout.reportsQuery({ project: 'all', limit: 50 }), '?limit=50');
    assert.equal(scout.reportsQuery({ project: 'GGD', limit: 999 }), '?project=GGD&limit=200');
  });

  test('report paths are encoded', () => {
    assert.equal(scout.reportPath('a/b'), '/api/scout/reports/a%2Fb');
  });

  test('the page limit matches the API maximum in src/api/routers/scout.py', () => {
    const py = readFileSync(fileURLToPath(new URL('../../api/routers/scout.py', import.meta.url)), 'utf8');
    assert.match(py, new RegExp(`limit: int = Query\\(${scout.PAGE}, ge=1, le=${scout.MAX_LIMIT}\\)`));
  });
});

describe('answerParts', () => {
  test('turns [n] for a known source into a reference and keeps the rest as text', () => {
    assert.deepEqual(scout.answerParts('A [1] and [2], not [3] or [0].', 2), [
      { text: 'A ' }, { source: 1, label: '[1]' }, { text: ' and ' }, { source: 2, label: '[2]' },
      { text: ', not [3] or [0].' },
    ]);
  });

  test('an answer with no sources is one piece of text', () => {
    assert.deepEqual(scout.answerParts('Offline [1].', 0), [{ text: 'Offline [1].' }]);
    assert.deepEqual(scout.answerParts('', 3), []);
  });
});

describe('filterReports', () => {
  test('every word must match the question or the preview', () => {
    const list = [report(), report({ id: 'r2', question: 'Coolify backups', answer_preview: 'rclone' })];
    assert.deepEqual(scout.filterReports(list, '').map(r => r.id), ['r1', 'r2']);
    assert.deepEqual(scout.filterReports(list, 'metasearch').map(r => r.id), ['r1']);
    assert.deepEqual(scout.filterReports(list, 'coolify RCLONE').map(r => r.id), ['r2']);
    assert.deepEqual(scout.filterReports(list, 'coolify metasearch'), []);
  });
});

describe('answerCandidates', () => {
  const since = Date.parse('2026-12-24T10:00:00Z');
  const waiting = { question: 'Q?', sensitive: false, since, known: ['old'], requestedBy: 'hunter' };
  const at = (seconds) => new Date(since + seconds * 1000).toISOString();

  test('takes a new report of the same question, never one listed before it was asked', () => {
    const list = [report({ id: 'old', question: 'Q?', created_at: at(1) }),
      report({ id: 'other', question: 'Other?', created_at: at(30) }),
      report({ id: 'new', question: 'Q?', created_at: at(40) })];
    assert.deepEqual(scout.answerCandidates(list, waiting).map(r => r.id), ['new']);
    assert.deepEqual(scout.answerCandidates(list.slice(0, 2), waiting), []);
  });

  test('allows two minutes of clock skew, not more', () => {
    assert.equal(scout.answerCandidates([report({ id: 'n', question: 'Q?', created_at: at(-100) })], waiting).length, 1);
    assert.equal(scout.answerCandidates([report({ id: 'n', question: 'Q?', created_at: at(-200) })], waiting).length, 0);
  });

  test('every new private report is a candidate for a private question, never for an open one', () => {
    const priv = { ...waiting, sensitive: true };
    const list = [report({ id: 'p1', question: null, answer_preview: null, sensitive: true, created_at: at(20) }),
      report({ id: 'p2', question: null, answer_preview: null, sensitive: true, created_at: at(30) })];
    assert.deepEqual(scout.answerCandidates(list, priv).map(r => r.id), ['p1', 'p2']);
    assert.deepEqual(scout.answerCandidates(list, waiting), []);
  });

  test('a report someone else asked never counts', () => {
    const list = [report({ id: 'bot', question: 'Q?', created_at: at(10), requested_by: 'telegram-bot' })];
    assert.deepEqual(scout.answerCandidates(list, waiting), []);
    assert.equal(scout.answerCandidates(list, { ...waiting, requestedBy: 'telegram-bot' }).length, 1);
  });

  test('without the earlier list, nothing is taken for the answer', () => {
    const blind = { ...waiting, known: null };
    assert.deepEqual(scout.answerCandidates([report({ id: 'a', question: 'Q?', created_at: at(-1) })], blind), []);
    assert.deepEqual(scout.answerCandidates([report({ id: 'b', question: 'Q?', created_at: at(1) })], blind), []);
  });

  test('a whole report goes on the list in the list\'s shape', () => {
    const detail = { ...report({ id: 'p', sensitive: true, question: 'secret', answer_preview: 'secret answer' }),
      answer: 'secret answer', sources: [] };
    const row = scout.asListItem(detail);
    assert.equal(row.question, null);
    assert.equal(row.answer_preview, null);
    assert.ok(!('answer' in row) && !('sources' in row));
    assert.deepEqual(scout.filterReports([row], 'secret'), []);
    const open = scout.asListItem({ ...report(), answer: 'a', sources: [] });
    assert.equal(open.question, 'What is SearXNG?');
  });

  test('a private report is never found by searching', () => {
    const list = [report({ id: 'p', question: null, answer_preview: null, sensitive: true })];
    assert.deepEqual(scout.filterReports(list, 'anything'), []);
  });
});

describe('labels', () => {
  test('provider in words', () => {
    assert.equal(scout.providerLabel(report()), 'web + Nemotron');
    assert.equal(scout.providerLabel(report({ provider_used: 'local' })), 'web + local model');
    assert.equal(scout.providerLabel(report({ provider_used: 'grok' })), 'live web and X, Grok');
    assert.equal(scout.providerLabel(report({ provider_used: 'local', sensitive: true })), 'offline, local model');
  });

  test('project label and seconds', () => {
    assert.equal(scout.projectLabel(null), 'no project');
    assert.equal(scout.projectLabel({ id: 'p', apex_id: 'SAAS-1', key: null, name: 'x' }), 'SAAS-1');
    assert.equal(scout.seconds(950), '950 ms');
    assert.equal(scout.seconds(12345), '12.3 s');
    assert.equal(scout.seconds(null), '');
  });
});

describe('research errors', () => {
  test('a lost answer may still be stored; Scout failing is final', () => {
    assert.equal(scout.mayStillFinish(null, null), true);
    assert.equal(scout.mayStillFinish(524, null), true);
    assert.equal(scout.mayStillFinish(504, null), true);
    assert.equal(scout.mayStillFinish(500, null), true); // the proxy gave up waiting
    assert.equal(scout.mayStillFinish(502, null), true);
    assert.equal(scout.mayStillFinish(502, 'Scout could not answer: the search found nothing'), false);
    assert.equal(scout.mayStillFinish(500, 'Scout failed with an internal error'), false);
    assert.equal(scout.mayStillFinish(404, 'No project with key ZZZ'), false);
    assert.equal(scout.mayStillFinish(422, null), false);
  });

  test('the words shown', () => {
    assert.equal(scout.researchError(502, 'Scout could not answer: x'), 'Scout could not answer: x');
    assert.equal(scout.researchError(404, null), 'That project no longer exists.');
    assert.match(scout.researchError(422, null), /2,000/);
    assert.equal(scout.researchError(500, null), 'Scout could not answer.');
  });
});
