// Tests for lib/prompts.ts: the prompt archive on the Reuse page.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/prompts.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const prompts = compiled.exports;

const entry = (extra = {}) => ({
  id: 'e1', title: 'Add a page', kind: 'build', prompt: 'Add a page\nplease', result: null,
  project: null, model: 'claude-x', link: null, tags: ['ui', 'page'], rating: null, note: null, ...extra,
});

test('what was just saved shows even when the list does not have it', () => {
  const saved = entry({ id: 'e2' });
  const ids = (items, one) => prompts.withSaved(items, one).map(item => item.id);
  assert.deepEqual(ids([entry()], saved), ['e2', 'e1']);
  assert.deepEqual(ids([entry(), saved], saved), ['e1', 'e2']);
  assert.deepEqual(ids([], saved), ['e2']);
  assert.deepEqual(ids([entry()], null), ['e1']);
});

test('a change shows in the list at once', () => {
  const list = { items: [entry(), entry({ id: 'e2' })], total: 30, routing: [] };
  const edited = entry({ title: 'New' });
  assert.deepEqual(prompts.withChange(list, 'e1', edited), { ...list, items: [edited, list.items[1]] });
  assert.deepEqual(prompts.withChange(list, 'e1', null), { ...list, items: [list.items[1]], total: 29 });
  assert.equal(prompts.withChange(list, 'e9', null), list);
});

test('a copy is counted, and an answer that comes late undoes nothing', () => {
  const listed = entry({ title: 'New', used_count: 0, last_used_at: null });
  const used = entry({ title: 'Old', used_count: 1, last_used_at: '2026-12-31T04:00:00Z' });
  const counted = { ...listed, used_count: 1, last_used_at: used.last_used_at };
  assert.deepEqual(prompts.withUse(listed, used), counted);
  assert.equal(prompts.withUse(counted, { ...used, used_count: 0 }), counted);
  const other = entry({ id: 'e2', used_count: 0 });
  assert.equal(prompts.withUse(other, used), other);
});

describe('paths', () => {
  test('the list asks for what the filters say', () => {
    assert.equal(prompts.promptsPath({}), '/api/prompts?limit=20');
    assert.equal(prompts.promptsPath({ search: ' a & b ', kind: 'all', best: false }), '/api/prompts?q=a+%26+b&limit=20');
    assert.equal(prompts.promptsPath({ kind: 'build', best: true, limit: 999 }), '/api/prompts?kind=build&best=true&limit=200');
  });
  test('an id cannot change the path', () => {
    assert.equal(prompts.promptPath('a/b'), '/api/prompts/a%2Fb');
    assert.equal(prompts.promptPath('x', 'used'), '/api/prompts/x/used');
    assert.equal(prompts.keepReportPath('r/1'), '/api/prompts/scout/r%2F1');
  });
});

describe('words', () => {
  test('cost', () => {
    assert.equal(prompts.costText(null, true), null);
    assert.equal(prompts.costText(0, false), 'free');
    assert.equal(prompts.costText(1.234, false), '$1.23');
    assert.equal(prompts.costText(1.234, true), 'worth $1.23, on a plan');
    assert.equal(prompts.costText(0.002, false), 'under $0.01');
  });
  test('how a build went', () => {
    assert.equal(prompts.buildText({ tries: null, pr_commits: null }), null);
    assert.equal(prompts.buildText({ tries: 1, pr_commits: 1 }), 'built at the first try, merged as built');
    assert.equal(prompts.buildText({ tries: 3, pr_commits: 2 }), 'took 3 tries, 2 commits before the merge');
    assert.equal(prompts.buildText({ tries: null, pr_commits: 1 }), 'merged as built');
  });
  test('where one came from', () => {
    assert.equal(prompts.sourceText({ source: 'forge', source_ref: 'APX-9' }), 'Forge APX-9');
    assert.equal(prompts.sourceText({ source: 'scout', source_ref: null }), 'Scout');
    assert.equal(prompts.sourceText({ source: 'manual', source_ref: null }), 'added by hand');
  });
  test('a model', () => {
    const row = { kind: 'build', model: 'm', kept: 3, builds: 3, first_time: 2, rating: null, cost_usd: 1.5, on_a_plan: true };
    assert.equal(prompts.routingText(row), '3 kept · 2 of 3 builds merged untouched at the first try · worth $1.50, on a plan, median');
    assert.equal(prompts.routingText({ ...row, kept: 1, builds: 0, rating: 4.5, cost_usd: null }), '1 kept · rated 4.5 on average');
  });
  test('errors', () => {
    assert.equal(prompts.promptError('save it', 422, 'That text holds a private key'), 'That text holds a private key');
    assert.equal(prompts.promptError('save it', 500, 'x'), 'Could not save it.');
    assert.equal(prompts.promptError('open it', 404, null), 'That entry is no longer there.');
    assert.equal(prompts.promptError('keep it', 404, null, 'That report is gone.'), 'That report is gone.');
  });
});

describe('the form', () => {
  const form = (extra = {}) => ({ ...prompts.emptyForm(), prompt: ' Do it ', ...extra });
  test('a new entry', () => {
    assert.deepEqual(prompts.bodyOf(form({ project: 'apx', tags: ' UI, UI,,x ', rating: '4' })).body, {
      title: null, kind: 'other', prompt: 'Do it', result: null, project: 'APX', model: null, link: null,
      tags: ['UI', 'x'], rating: 4, note: null,
    });
  });
  test('plain mistakes', () => {
    for (const [extra, message] of [
      [{ prompt: ' ' }, /prompt/], [{ project: 'A1' }, /project key/], [{ link: 'example.com' }, /https/],
      [{ tags: 'x'.repeat(41) }, /40/], [{ tags: Array.from({ length: 21 }, (_, n) => `t${n}`).join() }, /20/],
    ]) assert.match(prompts.bodyOf(form(extra)).error, message);
  });
  test('an edit sends only what changed', () => {
    const before = prompts.formOf(entry());
    assert.deepEqual(prompts.bodyOf(before, before), { body: {} });
    assert.deepEqual(prompts.bodyOf({ ...before, rating: '5', tags: 'ui,  page' }, before), { body: { rating: 5 } });
    assert.deepEqual(prompts.bodyOf({ ...before, model: '' }, before), { body: { model: null } });
    assert.match(prompts.bodyOf({ ...before, title: ' ' }, before).error, /title/);
  });
  test('only what this save took out is told', () => {
    const saved = entry({ prompt: 'Use [redacted]', result: 'ok', tags: ['[redacted]'], project: { key: 'APX' } });
    assert.equal(prompts.wasRedacted({ prompt: 'Use ghp_x' }, saved), true);
    assert.equal(prompts.wasRedacted({ prompt: 'Use [redacted]' }, saved), false);
    assert.equal(prompts.wasRedacted({ tags: ['ghp_x'] }, saved), true);
    assert.equal(prompts.wasRedacted({ result: 'ok', project: 'APX', rating: 5 }, saved), false);
    assert.equal(prompts.wasRedacted({ note: null }, saved), false);
  });
  test('a stored value the form would refuse does not block another edit', () => {
    const before = prompts.formOf(entry({ link: 'http://[redacted]@x/ y' }));
    assert.deepEqual(prompts.bodyOf({ ...before, note: 'n' }, before), { body: { note: 'n' } });
  });
});

test('the kinds and limits are the API\'s', () => {
  const rules = readFileSync(new URL('../../scribe/prompt_rules.py', import.meta.url), 'utf8');
  const kinds = rules.match(/^KINDS = \(([^)]*)\)/m)[1].match(/"([^"]+)"/g).map(k => k.slice(1, -1));
  assert.deepEqual(prompts.KINDS, kinds);
  assert.equal(prompts.MAX_TAGS, Number(rules.match(/^MAX_TAGS = (\d+)/m)[1]));
  assert.equal(prompts.MAX_TAG, Number(rules.match(/^MAX_TAG = (\d+)/m)[1]));
});
