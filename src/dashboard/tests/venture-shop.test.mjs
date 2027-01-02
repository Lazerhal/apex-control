// Tests for lib/venture-shop.ts: the machine shop's part of the Ventures page.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/venture-shop.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const lib = compiled.exports;
const python = name => readFileSync(new URL(`../../ventures/${name}.py`, import.meta.url), 'utf8');
const limit = (text, name) => Number(text.match(new RegExp(`\\n    ${name}: str = Field\\("", max_length=([\\d_]+)\\)`))[1].replace('_', ''));

const ask = (extra = {}) => ({ ...lib.NO_ASK, ...extra });

test('the facts and the ask are the API\'s, with its limits', () => {
  const text = python('shop');
  for (const { name, max } of lib.FACT_FIELDS) assert.equal(max, limit(text, name), name);
  assert.deepEqual(lib.FACT_FIELDS.map(f => f.name), Object.keys(lib.NO_FACTS));
  assert.deepEqual([lib.WHO_MAX, lib.THEIRS_MAX, lib.SAY_MAX], ['who', 'theirs', 'say'].map(name => limit(text, name)));
  const kinds = python('shop_kinds').match(/NAMES = \{(.+)\}/)[1];
  for (const { kind, label } of lib.ASK_KINDS) assert.ok(kinds.includes(`"${kind}": "${label}"`), kind);
});

test('what is missing in an ask is said before it is sent', () => {
  assert.match(lib.askError(ask()), /Paste the message/);
  assert.equal(lib.askError(ask({ theirs: 'Can you make this?' })), null);
  assert.match(lib.askError(ask({ kind: 'followup' })), /Name the draft/);
  assert.equal(lib.askError(ask({ kind: 'followup', follows: 'A-3' })), null);
  assert.match(lib.askError(ask({ kind: 'intro', say: 'Hello' })), /Name the business/);
  assert.match(lib.askError(ask({ kind: 'intro', who: 'Example Farms' })), /what it should be about/);
  assert.equal(lib.askError(ask({ theirs: '🙂'.repeat(lib.THEIRS_MAX) })), null);
  assert.match(lib.askError(ask({ theirs: 'x'.repeat(lib.THEIRS_MAX + 1) })), /6,000 characters/);
  assert.match(lib.askError(ask({ theirs: 'x', say: 'x'.repeat(lib.SAY_MAX + 1) })), /2,000 characters/);
  assert.match(lib.askError(ask({ theirs: 'x', who: 'x'.repeat(lib.WHO_MAX + 1) })), /120 characters/);
});

test('only a follow-up names an earlier draft', () => {
  assert.deepEqual(lib.askBody(ask({ theirs: ' Hi ', follows: 'A-3' })), ask({ theirs: 'Hi' }));
  assert.equal(lib.askBody(ask({ kind: 'followup', follows: ' A-3 ' })).follows, 'A-3');
});

test('facts are sent without the space around them', () => {
  assert.deepEqual(lib.factsBody({ ...lib.NO_FACTS, work: ' Brackets \n\n' }), { ...lib.NO_FACTS, work: 'Brackets' });
});

test('facts that are too long are named', () => {
  assert.equal(lib.factsError(lib.NO_FACTS), null);
  assert.match(lib.factsError({ ...lib.NO_FACTS, area: 'x'.repeat(501) }), /^Its area is too long: at most 500/);
});

test('a follow-up can name the shop\'s approved drafts', () => {
  const draft = extra => ({ key: 'A-1', role: 'cro', state: 'ready', kind_name: 'Reply to a lead', where: 'To Dana. You send it yourself', ...extra });
  assert.deepEqual(lib.followable([draft(), draft({ key: 'A-2', state: 'waiting' }), draft({ key: 'A-3', role: 'cmo' }), draft({ key: 'A-4', state: 'posted' })]),
    [{ key: 'A-1', label: 'Reply to a lead. To Dana' }, { key: 'A-4', label: 'Reply to a lead. To Dana' }]);
});

test('a name with a dot in it stays whole in the list, as the API writes it', () => {
  const where = "To Dr. Dana St. Example. You send it yourself: APEX has no address of theirs";
  assert.ok(python('shop_words').includes(". You send it yourself: APEX has no address of theirs"));
  const [found] = lib.followable([{ key: 'A-1', role: 'cro', state: 'ready', kind_name: 'Reply to a lead', where }]);
  assert.equal(found.label, 'Reply to a lead. To Dr. Dana St. Example');
});

test('a form with something typed in it is not written over unasked', () => {
  assert.equal(lib.typed(lib.NO_ASK), false);
  assert.equal(lib.typed({ ...lib.NO_ASK, kind: 'intro', say: ' ' }), false);
  for (const name of ['who', 'theirs', 'say']) assert.equal(lib.typed({ ...lib.NO_ASK, [name]: 'x' }), true);
});

test('the places to fill in are counted as the API marks them', () => {
  assert.ok(python('drafts').includes(String.raw`MARK = re.compile(r"\[(?:fill in|check): [^\[\]]+\]")`));
  assert.equal(lib.openPlaces({ subject: null, text: 'It is [fill in: the price]. [check: We can (fill in: how).] See [1].' }), 2);
  assert.equal(lib.openPlaces({ subject: '[fill in: the subject]', text: 'Hi' }), 1);
});

test('a call that failed says why', () => {
  assert.match(lib.shopError('ask', null, null), /^No answer came back/);
  assert.match(lib.shopError('ask', 403, 'x'), /owner’s login/);
  assert.equal(lib.shopError('ask', 422, 'Paste the message to reply to'), 'Paste the message to reply to.');
  assert.match(lib.shopError('ask', 422, null), /refused the words/);
  assert.equal(lib.shopError('ask', 500, null), 'Could not ask. Try again.');
});
