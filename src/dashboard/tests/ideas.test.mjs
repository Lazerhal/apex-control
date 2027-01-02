// Tests for lib/ideas.ts: the Ideas page's form checks, filtering, sorting and counts.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/ideas.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const ideas = compiled.exports;

const idea = (n, extra = {}) => ({
  id: `idea-${String(n).padStart(2, '0')}`,
  title: `Idea ${n}`,
  raw_description: `Description ${n}`,
  score_total: null,
  recommendation: null,
  status: 'new',
  source: 'telegram',
  created_at: new Date(Date.UTC(2026, 11, 1, 0, 0, n)).toISOString(),
  intake: null,
  ...extra,
});

describe('charCount', () => {
  test('counts an emoji as one character, as Python does', () => {
    assert.equal(ideas.charCount('ab'), 2);
    assert.equal(ideas.charCount('🙂'), 1);
    assert.equal('🙂'.length, 2);
  });
});

describe('hasUnstorableText', () => {
  test('accepts ordinary text and whole emoji', () => {
    assert.equal(ideas.hasUnstorableText('A calculator for X 🙂'), false);
  });
  test('refuses a null character', () => {
    assert.equal(ideas.hasUnstorableText('a\u0000b'), true);
  });
  test('refuses half of a surrogate pair', () => {
    assert.equal(ideas.hasUnstorableText('a\ud83d'), true);
    assert.equal(ideas.hasUnstorableText('\ude42b'), true);
    assert.equal(ideas.hasUnstorableText('\ud83dx'), true);
  });
});

describe('ideaFormError', () => {
  test('passes a title and description', () => {
    assert.equal(ideas.ideaFormError({ title: 'New tool', description: 'A calculator' }), null);
  });
  test('needs a title', () => {
    assert.match(ideas.ideaFormError({ title: '   ', description: 'x' }), /title/);
  });
  test('needs a description', () => {
    assert.match(ideas.ideaFormError({ title: 'x', description: ' \n ' }), /Describe/);
  });
  test('allows exactly the limit and refuses one more, counted after trimming', () => {
    const exact = 'a'.repeat(ideas.TITLE_MAX);
    assert.equal(ideas.ideaFormError({ title: `  ${exact}  `, description: 'x' }), null);
    assert.match(ideas.ideaFormError({ title: exact + 'a', description: 'x' }), /120/);
  });
  test('counts emoji the way the API does', () => {
    const emoji = '🙂'.repeat(ideas.TITLE_MAX);
    assert.equal(ideas.ideaFormError({ title: emoji, description: 'x' }), null);
  });
  test('refuses text the database cannot store', () => {
    assert.match(ideas.ideaFormError({ title: 'ok', description: 'bad\u0000' }), /can’t be saved/);
  });
});

describe('ideaPayload', () => {
  test('trims both fields and marks the source as the dashboard, with questions to follow', () => {
    assert.deepEqual(ideas.ideaPayload({ title: ' New tool ', description: ' A calculator \n' }), {
      title: 'New tool',
      raw_description: 'A calculator',
      source: 'dashboard',
      ask: true,
    });
  });
});

describe('intakeState', () => {
  const id = '3fa2-c1de';
  const intake = (extra = {}) => ({ status: 'done', stopped: false, asked: true, question: null, fields: [
    { name: 'problem', label: 'Problem', value: 'late quotes', source: 'said' },
    { name: 'reach', label: 'How people find it', value: 'forums', source: 'guess' },
  ], ...extra });
  test('says what Austin waits for', () => {
    const question = { number: 2, total: 5, text: 'Who is it for?' };
    assert.match(ideas.intakeState({ id, status: 'new', intake: intake({ status: 'asking', question }) }), /question 2 of 5: Who is it for\?$/);
    assert.match(ideas.intakeState({ id, status: 'new', intake: intake({ status: 'to_read' }) }), /reads it/);
    assert.match(ideas.intakeState({ id, status: 'new', intake: intake({ status: 'to_finish' }) }), /filled in/);
  });
  test('says how to go on while something is only guessed or empty', () => {
    assert.equal(ideas.intakeState({ id, status: 'new', intake: intake() }), 'The questions are over. Send Austin /idea 3fa2c1 ask to go on.');
    assert.match(ideas.intakeState({ id, status: 'new', intake: intake({ stopped: true }) }), /^You stopped the questions\./);
    assert.equal(ideas.intakeState({ id, status: 'new', intake: intake({ asked: false }) }), 'Austin never asked about this one. Send Austin /idea 3fa2c1 ask to start.');
    const said = intake().fields.map(f => ({ ...f, source: 'said' }));
    assert.match(ideas.intakeState({ id, status: 'new', intake: intake({ fields: said }) }), /every part/);
  });
  test('an idea that moved on waits for nothing', () => {
    const question = { number: 2, total: 5, text: 'Who is it for?' };
    assert.equal(ideas.intakeState({ id, status: 'archived', intake: intake({ status: 'asking', question }) }), 'The idea is archived: nothing more is asked about it.');
  });
});

describe('saveError', () => {
  test('explains a refused idea, a rate limit and anything else', () => {
    assert.match(ideas.saveError(422), /refused/);
    assert.match(ideas.saveError(429), /Too many/);
    assert.match(ideas.saveError(500), /Could not save/);
    assert.match(ideas.saveError(null), /Could not save/);
  });
});

describe('statusOptions', () => {
  test('lists each status once, new first, then A to Z', () => {
    const list = [idea(1, { status: 'scored' }), idea(2), idea(3, { status: 'backlog' }), idea(4, { status: 'scored' })];
    assert.deepEqual(ideas.statusOptions(list), ['new', 'backlog', 'scored']);
  });
  test('keeps the picked one when no idea has it any more', () => {
    assert.deepEqual(ideas.statusOptions([idea(1)], 'spec_ready'), ['new', 'spec_ready']);
    assert.deepEqual(ideas.statusOptions([idea(1)], 'new'), ['new']);
    assert.deepEqual(ideas.statusOptions([idea(1)], 'all'), ['new']);
  });
  test('is empty with no ideas', () => {
    assert.deepEqual(ideas.statusOptions([]), []);
  });
});

describe('filterIdeas', () => {
  const list = [
    idea(1, { title: 'Quote tracker', status: 'new' }),
    idea(2, { raw_description: 'Tracks CNC jobs', status: 'backlog' }),
    idea(3, { recommendation: 'Build it', status: 'scored' }),
  ];
  test('keeps every idea for all with no search', () => {
    assert.equal(ideas.filterIdeas(list, { status: 'all', search: '' }).length, 3);
  });
  test('filters by status', () => {
    assert.deepEqual(ideas.filterIdeas(list, { status: 'backlog', search: '' }).map(i => i.id), ['idea-02']);
  });
  test('searches title, description and recommendation, ignoring case and spaces', () => {
    assert.deepEqual(ideas.filterIdeas(list, { status: 'all', search: ' QUOTE ' }).map(i => i.id), ['idea-01']);
    assert.deepEqual(ideas.filterIdeas(list, { status: 'all', search: 'cnc' }).map(i => i.id), ['idea-02']);
    assert.deepEqual(ideas.filterIdeas(list, { status: 'all', search: 'build it' }).map(i => i.id), ['idea-03']);
  });
  test('finds ideas that hold every search word, in any order', () => {
    const mixed = [
      idea(1, { title: 'Quote tracker', raw_description: 'For CNC shops' }),
      idea(2, { title: 'CNC quote tool' }),
      idea(3, { title: 'Quote helper' }),
    ];
    assert.deepEqual(ideas.filterIdeas(mixed, { status: 'all', search: 'cnc quote' }).map(i => i.id), ['idea-01', 'idea-02']);
    assert.deepEqual(ideas.filterIdeas(mixed, { status: 'all', search: 'quote cnc' }).map(i => i.id), ['idea-01', 'idea-02']);
    assert.deepEqual(ideas.filterIdeas(mixed, { status: 'all', search: 'quote shops' }).map(i => i.id), ['idea-01']);
  });
  test('combines status and search', () => {
    assert.deepEqual(ideas.filterIdeas(list, { status: 'new', search: 'cnc' }), []);
  });
});

describe('sortIdeas', () => {
  test('puts the newest first', () => {
    const list = [idea(1), idea(3), idea(2)];
    assert.deepEqual(ideas.sortIdeas(list, 'newest').map(i => i.id), ['idea-03', 'idea-02', 'idea-01']);
  });
  test('puts the highest score first and unscored ideas last, newest first within each', () => {
    const list = [idea(1), idea(2, { score_total: 40 }), idea(3, { score_total: 80 }), idea(4), idea(5, { score_total: 40 })];
    assert.deepEqual(ideas.sortIdeas(list, 'score').map(i => i.id), ['idea-03', 'idea-05', 'idea-02', 'idea-04', 'idea-01']);
  });
  test('treats a score of 0 as scored', () => {
    const list = [idea(1), idea(2, { score_total: 0 })];
    assert.deepEqual(ideas.sortIdeas(list, 'score').map(i => i.id), ['idea-02', 'idea-01']);
  });
  test('settles equal times by id so the order never jumps', () => {
    const at = '2026-12-01T00:00:00.000Z';
    const list = [idea(2, { created_at: at }), idea(1, { created_at: at })];
    assert.deepEqual(ideas.sortIdeas(list, 'newest').map(i => i.id), ['idea-01', 'idea-02']);
  });
  test('does not change the list it was given', () => {
    const list = [idea(1), idea(2)];
    ideas.sortIdeas(list, 'newest');
    assert.deepEqual(list.map(i => i.id), ['idea-01', 'idea-02']);
  });
});

describe('countIdeas', () => {
  test('counts all, new and scored ideas', () => {
    const list = [idea(1), idea(2, { score_total: 0, status: 'scored' }), idea(3, { score_total: 70 })];
    assert.deepEqual({ ...ideas.countIdeas(list) }, { total: 3, new: 2, scored: 2 });
  });
});

describe('excerpt', () => {
  test('keeps short text as one line', () => {
    assert.equal(ideas.excerpt('one\n two'), 'one two');
  });
  test('cuts long text with an ellipsis, without splitting an emoji', () => {
    assert.equal(ideas.excerpt('abcdef', 3), 'abc…');
    assert.equal(ideas.excerpt('🙂🙂🙂🙂', 2), '🙂🙂…');
  });
});

describe('ago', () => {
  const now = Date.UTC(2026, 11, 21, 12, 0, 0);
  test('says how long ago in the largest whole unit', () => {
    assert.equal(ideas.ago(new Date(now - 30_000).toISOString(), now), 'just now');
    assert.equal(ideas.ago(new Date(now - 5 * 60_000).toISOString(), now), '5m ago');
    assert.equal(ideas.ago(new Date(now - 3 * 3_600_000).toISOString(), now), '3h ago');
    assert.equal(ideas.ago(new Date(now - 2 * 86_400_000).toISOString(), now), '2d ago');
  });
  test('treats a future time as just now and a bad time as blank', () => {
    assert.equal(ideas.ago(new Date(now + 60_000).toISOString(), now), 'just now');
    assert.equal(ideas.ago('not a date', now), '');
  });
});
