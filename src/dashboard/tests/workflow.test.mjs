// Tests for the Workflow page: lib/workflow.ts (the words, where a card leads, what moved, when it looks
// again), and that its styles keep still where they should.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('..', import.meta.url));
const ts = createRequire(root + 'package.json')('typescript');
function load(file, modules = {}) {
  const { outputText } = ts.transpileModule(readFileSync(`${root}lib/${file}`, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  const compiled = { exports: {} };
  new Function('require', 'module', 'exports', outputText)(name => modules[name], compiled, compiled.exports);
  return compiled.exports;
}
const lib = load('workflow.ts', { './event-feed': load('event-feed.ts'), './forge': load('forge.ts') });

const job = (id, extra = {}) => ({
  id, ref: `APX-${id}`, title: 'Widen the button', kind: 'request', project: 'APX', stage: 'build', state: 'waiting',
  now: 'Waits for Forge.', next: null, request: null, url: null, changed_at: null, ...extra,
});
const stages = [['idea', 'Idea'], ['spec', 'Spec'], ['approval', 'Your OK'], ['build', 'Build'], ['review', 'Review'], ['live', 'Live']]
  .map(([id, name]) => ({ id, name, about: '' }));
const board = (jobs = [], extra = {}) => ({ days: 14, cut: false, paused: false, rest: null, backlog: 0, other_approvals: 0, stages, jobs, ...extra });

describe('the headline', () => {
  const say = (...states) => lib.headline(board(states.map((state, i) => job(i, { state }))));
  test('opens with what waits for his OK', () => {
    assert.equal(say('approval', 'approval', 'moving'), '2 jobs wait for your OK. 1 is being worked on now.');
    assert.equal(say('approval', 'trouble', 'yours'),
      '1 job waits for your OK. 1 needs a look. 1 is yours to take further. Nothing is being worked on now.');
    assert.equal(say('live', 'waiting'), 'Nothing waits for your OK. Nothing is being worked on now.');
  });
  test('never says that nothing waits above approvals that do', () => {
    const b = board([job(1)], { other_approvals: 1 });
    assert.match(lib.headline(b), /^No job waits for your OK\./);
    assert.equal(lib.others(b), '1 approval that is for no job here waits');
    assert.equal(lib.others(board([job(1, { state: 'approval' })], { other_approvals: 2 })), '2 approvals that are for no job here wait too');
    assert.equal(lib.others(board()), null);
  });
  test('says how to start when there is nothing', () => {
    assert.match(say(), /^Nothing is on its way\. Start with an idea/);
  });
});

describe('the cards of a stage', () => {
  const seen = (states, focused) => lib.visible(states.map((state, i) => job(i, { state })), focused).map(j => j.id);
  test('are the first six, and each one that wants something from him', () => {
    assert.deepEqual(seen(Array(8).fill('waiting')), [0, 1, 2, 3, 4, 5]);
    assert.equal(seen(Array(8).fill('approval')).length, 8);
    assert.deepEqual(seen([...Array(7).fill('approval'), 'trouble', 'waiting']), [0, 1, 2, 3, 4, 5, 6, 7]);
  });
  test('keep the one the keyboard is on', () => {
    assert.deepEqual(seen(Array(8).fill('waiting'), 7), [0, 1, 2, 3, 4, 5, 7]);
  });
});

describe('where a card leads', () => {
  const pr = 'https://github.com/Lazerhal/apex-control/pull/3';
  const to = extra => { const { label, href, outside } = lib.action(job(1, extra)); return [label, href, outside]; };
  test('an approval is read and decided on its own page, never here', () => {
    assert.deepEqual(to({ request: 'A-12', state: 'approval', url: pr }), ['Read and decide A-12', '/dashboard/approvals', false]);
    const page = readFileSync(`${root}app/dashboard/workflow/page.tsx`, 'utf8');
    assert.doesNotMatch(page + readFileSync(`${root}lib/workflow.ts`, 'utf8'), /method:/);
  });
  test('the others to where they are looked at', () => {
    assert.deepEqual(to({ url: pr }), ['Open the pull request', pr, true]);
    assert.deepEqual(to({ kind: 'idea', state: 'approval' }), ['Read the spec', '/dashboard/ideas', false]);
    assert.deepEqual(to({ kind: 'idea', state: 'yours' }), ['Open Ideas', '/dashboard/ideas', false]);
    assert.deepEqual(to({}), ['Open Forge', '/dashboard/forge', false]);
  });
  test('only an address on GitHub becomes a link', () => {
    for (const url of ['javascript:alert(1)', 'https://github.com.example.com/a', 'http://github.com/a']) {
      assert.equal(to({ url })[1], '/dashboard/forge');
    }
  });
});

describe('what moved', () => {
  test('nothing on the first board: it happened before he looked', () => {
    assert.deepEqual(lib.moves(null, board([job(1)])), []);
  });
  test('a job in another stage and a new one, not one that changed in its stage or left', () => {
    const before = board([job(1), job(2), job(3)]);
    const after = board([job(1, { stage: 'review' }), job(2, { state: 'moving' }), job(4)]);
    const moved = lib.moves(before, after);
    assert.deepEqual(moved, [{ id: 1, ref: 'APX-1', from: 'build', to: 'review' }, { id: 4, ref: 'APX-4', from: null, to: 'build' }]);
    assert.deepEqual(moved.map(m => lib.moveWords(m, stages)), ['APX-1 went from Build to Review.', 'APX-4 is new in Build.']);
  });
});

// The watch with a clock that only turn() moves, and answers that wait for answer()
function watch({ hidden = false } = {}) {
  const log = { boards: [], status: [], errors: 0, loads: 0, sources: [] };
  let now = 0, timers = [], changed, waiting = null;
  const settle = async () => { for (let i = 0; i < 12; i++) await null; };
  const stop = lib.startWatch({
    load: () => { log.loads++; return new Promise((ok, no) => { waiting = { ok, no }; }); },
    createSource: () => { const s = { closed: false, close() { this.closed = true; } }; log.sources.push(s); return s; },
    onBoard: b => log.boards.push(b), onStatus: s => log.status.push(s), onError: () => { log.errors++; },
    isHidden: () => hidden,
    onVisibility: f => { changed = f; return () => { changed = null; }; },
    setTimer: (fn, ms) => { const t = { fn, at: now + ms }; timers.push(t); return t; },
    clearTimer: t => { timers = timers.filter(x => x !== t); },
  });
  const source = () => log.sources.at(-1);
  return {
    log, stop, source, listening: () => changed !== null, timers: () => timers.length,
    async answer(b = board()) { const w = waiting; waiting = null; w.ok(b); await settle(); },
    async fail() { const w = waiting; waiting = null; w.no(new Error('down')); await settle(); },
    async open() { source().onopen(); await settle(); },
    async event(kind, seq = 1) { source().onmessage({ data: JSON.stringify({ id: String(seq), seq, created_at: 'x', kind }) }); await settle(); },
    async turn(ms) {
      const end = now + ms;
      for (let next; (next = timers.filter(t => t.at <= end).sort((a, b) => a.at - b.at)[0]);) {
        now = next.at;
        timers = timers.filter(t => t !== next);
        next.fn();
        await settle();
      }
      now = end;
    },
    async hide(value) { hidden = value; changed(); await settle(); },
  };
}

describe('when it looks again', () => {
  test('at once, then once the stream is open, then when an event is about a job', async () => {
    const w = watch();
    assert.equal(w.log.loads, 1);
    await w.answer();
    assert.equal(w.log.sources.length, 1);
    await w.open();
    await w.turn(lib.RING_MS);
    assert.equal(w.log.loads, 2);
    await w.answer();
    for (const kind of ['job.completed', 'machine.alert_started', 'auth.login_success']) await w.event(kind);
    await w.turn(lib.RING_MS);
    assert.equal(w.log.loads, 2);
    await w.event('change_request.status_changed');
    await w.event('forge.pr_merged');
    await w.turn(lib.RING_MS);
    assert.equal(w.log.loads, 3); // together
    await w.answer();
    assert.equal(w.log.boards.length, 3);
  });

  test('once a minute without an event, and sooner after a look that failed', async () => {
    const w = watch();
    await w.fail();
    assert.equal(w.log.errors, 1);
    await w.turn(lib.RETRY_MS);
    assert.equal(w.log.loads, 2);
    await w.answer();
    await w.turn(lib.POLL_MS - 1);
    assert.equal(w.log.loads, 2);
    await w.turn(1);
    assert.equal(w.log.loads, 3);
  });

  test('an event during a look asks once more, as that answer may be older', async () => {
    const w = watch();
    await w.answer();
    await w.event('idea.moved');
    await w.turn(lib.RING_MS);
    await w.event('idea.moved', 2);
    await w.turn(lib.RING_MS);
    assert.equal(w.log.loads, 2); // never two at a time
    await w.answer();
    await w.turn(lib.RING_MS);
    assert.equal(w.log.loads, 3);
  });

  test('during a game it closes the stream and looks once a minute, and listens again after it', async () => {
    const w = watch();
    await w.answer();
    const first = w.source();
    await w.event('gpu.hold.set');
    await w.turn(lib.RING_MS);
    await w.answer(board([], { rest: 'Hunter is gaming' }));
    assert.equal(first.closed, true);
    assert.equal(w.log.status.at(-1), 'resting');
    assert.equal(w.timers(), 1);
    await w.turn(lib.POLL_MS);
    assert.equal(w.log.loads, 3);
    await w.fail();
    await w.turn(lib.POLL_MS - 1); // a look that failed doesn't make it look more often
    assert.equal(w.log.loads, 3);
    await w.turn(1);
    await w.answer();
    assert.equal(w.log.sources.length, 2);
  });

  test('a hidden tab does nothing, and a late answer to it is dropped', async () => {
    const w = watch();
    await w.hide(true);
    await w.answer();
    assert.deepEqual([w.log.boards.length, w.log.sources.length, w.timers()], [0, 0, 0]);
    assert.equal(w.log.status.at(-1), 'hidden');
    await w.turn(10 * lib.POLL_MS);
    assert.equal(w.log.loads, 1);
    await w.hide(false);
    assert.equal(w.log.loads, 2);
    await w.answer();
    assert.equal(w.log.boards.length, 1);
    await w.hide(true);
    assert.deepEqual([w.source().closed, w.timers()], [true, 0]);
  });

  test('opened in a hidden tab it waits to be looked at', async () => {
    const w = watch({ hidden: true });
    assert.equal(w.log.loads, 0);
    await w.hide(false);
    assert.equal(w.log.loads, 1);
  });

  test('leaving the page stops everything', async () => {
    const w = watch();
    await w.answer();
    w.stop();
    assert.deepEqual([w.source().closed, w.timers(), w.listening()], [true, 0, false]);
  });
});

describe('the styles', () => {
  const css = readFileSync(`${root}app/dashboard/workflow/workflow.module.css`, 'utf8');
  const page = readFileSync(`${root}app/dashboard/workflow/page.tsx`, 'utf8');
  test('the dots run only where the page lets them, and never with less motion', () => {
    const runs = css.match(/[^}\n]*\{[^}]*animation(?:-name)?: run[^}]*\}/g);
    assert.equal(runs.length, 2);
    for (const rule of runs) assert.match(rule, /\[data-moving='true'\].*\[data-run='true'\]/);
    assert.match(css, /@media \(prefers-reduced-motion: reduce\) \{\s*\.stage\[data-moving='true'\] \.line > span\[data-run='true'\] \{ animation: none; \}/);
    assert.match(page, /const still = lessMotion \|\| board\?\.rest != null;/);
  });
  test('every class the page uses is there', () => {
    const used = new Set(Array.from(page.matchAll(/styles\.(\w+)/g), m => m[1]));
    assert.ok(used.size > 10);
    for (const name of used) assert.match(css, new RegExp(`\\.${name}\\b`), name);
  });
});
