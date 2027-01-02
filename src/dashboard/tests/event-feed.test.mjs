// Tests for lib/event-feed.ts: merging, parsing, and the reconnect behavior of startFeed.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/event-feed.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const feed = compiled.exports;

const ev = (n, extra = {}) => ({
  id: `id-${n}`,
  seq: n,
  created_at: new Date(Date.UTC(2026, 0, 1, 0, 0, n)).toISOString(),
  kind: 'k',
  source: 's',
  project_id: null,
  ...extra,
});

describe('mergeEvents', () => {
  test('puts the newest first', () => {
    assert.deepEqual(feed.mergeEvents([ev(1), ev(3)], [ev(2)]).map((e) => e.id), ['id-3', 'id-2', 'id-1']);
  });
  test('goes by seq when the clock stepped back between events', () => {
    const late = ev(2, { created_at: ev(0).created_at });
    assert.deepEqual(feed.mergeEvents([ev(1)], [late, ev(3)]).map((e) => e.id), ['id-3', 'id-2', 'id-1']);
  });
  test('drops duplicates by id', () => {
    assert.equal(feed.mergeEvents([ev(1), ev(2)], [ev(2), ev(3)]).length, 3);
  });
  test('caps the list, keeping the newest', () => {
    const merged = feed.mergeEvents([ev(1), ev(2), ev(3)], [ev(4)], 2);
    assert.deepEqual(merged.map((e) => e.id), ['id-4', 'id-3']);
  });
});

describe('parseEvent and labels', () => {
  test('parses a valid event and ignores junk', () => {
    assert.equal(feed.parseEvent(JSON.stringify(ev(1))).id, 'id-1');
    assert.equal(feed.parseEvent('not json'), null);
    assert.equal(feed.parseEvent('{"id": 1}'), null);
  });
  test('projectName handles missing and unknown projects', () => {
    assert.equal(feed.projectName(null, {}), '—');
    assert.equal(feed.projectName('p1', { p1: 'Alpha' }), 'Alpha');
    assert.equal(feed.projectName('p2', { p1: 'Alpha' }), 'Unknown project');
  });
  test('formatTime survives a bad date', () => {
    assert.equal(feed.formatTime('nope'), '—');
  });
  test('formatTime shows only the time of day for today', () => {
    const now = new Date(2026, 0, 15, 12, 0, 0);
    const iso = new Date(2026, 0, 15, 9, 30, 45).toISOString();
    const time = new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    assert.equal(feed.formatTime(iso, now.getTime()), time);
  });
  test('formatTime puts the short month and day before the time when the event is not from today', () => {
    const now = new Date(2026, 0, 15, 12, 0, 0);
    const iso = new Date(2026, 0, 14, 9, 30, 45).toISOString();
    const d = new Date(iso);
    const day = d.toLocaleDateString([], { month: 'short', day: 'numeric' });
    const time = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    assert.equal(feed.formatTime(iso, now.getTime()), `${day} ${time}`);
  });
  test('formatTime includes the day for an event from another year', () => {
    const now = new Date(2026, 0, 1, 0, 30, 0);
    const iso = new Date(2025, 11, 31, 23, 45, 0).toISOString();
    const d = new Date(iso);
    const day = d.toLocaleDateString([], { month: 'short', day: 'numeric' });
    const time = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    assert.equal(feed.formatTime(iso, now.getTime()), `${day} ${time}`);
  });
});

function harness({ fetchEvents } = {}) {
  const h = {
    sources: [],
    timers: [],
    statuses: [],
    list: [],
    fetchCalls: [],
    fetchEvents: fetchEvents ?? (async (limit) => (h.fetchCalls.push(limit), [])),
  };
  h.deps = {
    fetchEvents: (limit) => {
      h.fetchCalls.push(limit);
      return fetchEvents ? fetchEvents(limit) : Promise.resolve([]);
    },
    createSource: () => {
      const s = { onopen: null, onmessage: null, onerror: null, closed: false, close() { this.closed = true; } };
      h.sources.push(s);
      return s;
    },
    onEvents: (update) => { h.list = update(h.list); },
    onStatus: (s) => h.statuses.push(s),
    setTimer: (fn, ms) => { const t = { fn, ms, cleared: false }; h.timers.push(t); return t; },
    clearTimer: (t) => { t.cleared = true; },
  };
  return h;
}
const tick = () => new Promise((r) => setImmediate(r));

describe('startFeed', () => {
  test('loads the last 20 events once the stream is open, then appends streamed ones on top', async () => {
    const h = harness({ fetchEvents: async () => [ev(2), ev(1)] });
    feed.startFeed(h.deps);
    await tick();
    assert.deepEqual(h.fetchCalls, [], 'no history is requested before the stream is open');
    h.sources[0].onopen();
    await tick();
    assert.deepEqual(h.fetchCalls, [20]);
    h.sources[0].onmessage({ data: JSON.stringify(ev(3)) });
    assert.deepEqual(h.list.map((e) => e.id), ['id-3', 'id-2', 'id-1']);
    assert.deepEqual(h.statuses, ['connecting', 'live']);
  });

  test('an event committed while connecting is in the history or on the stream, never lost', async () => {
    const h = harness({ fetchEvents: async () => [ev(1)] });
    feed.startFeed(h.deps);
    h.sources[0].onopen();
    // ev(2) was committed after the history query ran, so only the stream carries it
    h.sources[0].onmessage({ data: JSON.stringify(ev(2)) });
    await tick();
    assert.deepEqual(h.list.map((e) => e.id), ['id-2', 'id-1']);
  });

  test('a streamed event that the history also returned appears once', async () => {
    const h = harness({ fetchEvents: async () => [ev(2)] });
    feed.startFeed(h.deps);
    h.sources[0].onopen();
    h.sources[0].onmessage({ data: JSON.stringify(ev(2)) });
    await tick();
    assert.equal(h.list.length, 1);
  });

  test('ignores a malformed message', async () => {
    const h = harness();
    feed.startFeed(h.deps);
    h.sources[0].onmessage({ data: 'garbage' });
    assert.equal(h.list.length, 0);
  });

  test('a stream error closes it, then reconnects and refetches after a delay', async () => {
    const h = harness();
    feed.startFeed(h.deps);
    h.sources[0].onopen();
    await tick();
    h.sources[0].onerror();
    assert.equal(h.sources[0].closed, true);
    assert.equal(h.statuses.at(-1), 'reconnecting');
    assert.equal(h.timers.length, 1);
    assert.equal(h.timers[0].ms, 1000);
    h.timers[0].fn();
    h.sources[1].onopen();
    await tick();
    assert.equal(h.sources.length, 2);
    assert.deepEqual(h.fetchCalls, [20, 20]);
  });

  test('a failed fetch also triggers a reconnect', async () => {
    const h = harness({ fetchEvents: async () => { throw new Error('boom'); } });
    feed.startFeed(h.deps);
    h.sources[0].onopen();
    await tick();
    assert.equal(h.statuses.at(-1), 'reconnecting');
    assert.equal(h.sources[0].closed, true);
    assert.equal(h.timers.length, 1);
  });

  test('retry delay doubles and stops at 30 seconds', async () => {
    const h = harness({ fetchEvents: async () => { throw new Error('boom'); } });
    feed.startFeed(h.deps);
    const delays = [];
    for (let i = 0; i < 8; i++) {
      h.sources.at(-1).onopen();
      await tick();
      const t = h.timers.at(-1);
      delays.push(t.ms);
      t.fn();
    }
    assert.deepEqual(delays, [1000, 2000, 4000, 8000, 16000, 30000, 30000, 30000]);
  });

  test('the delay keeps growing while the history loads but the stream never opens', async () => {
    const h = harness();
    feed.startFeed(h.deps);
    const delays = [];
    for (let i = 0; i < 4; i++) {
      h.sources.at(-1).onerror();
      delays.push(h.timers.at(-1).ms);
      h.timers.at(-1).fn();
    }
    assert.deepEqual(delays, [1000, 2000, 4000, 8000]);
    assert.deepEqual(h.fetchCalls, [], 'history is never loaded without an open stream');
  });

  test('a history fetch that finishes after the stream failed does not reset the delay', async () => {
    let resolve;
    const h = harness({ fetchEvents: () => new Promise((r) => (resolve = r)) });
    feed.startFeed(h.deps);
    h.sources[0].onopen();
    h.sources[0].onerror(); // stream drops while the history is still loading
    assert.equal(h.timers[0].ms, 1000);
    resolve([ev(1)]);
    await tick();
    assert.equal(h.list.length, 0, 'the failed attempt adds nothing');
    h.timers[0].fn();
    h.sources[1].onerror();
    assert.equal(h.timers[1].ms, 2000, 'backoff was not reset by the failed attempt');
  });

  test('a successful attempt resets the delay', async () => {
    const h = harness();
    feed.startFeed(h.deps);
    h.sources[0].onerror();
    h.timers[0].fn();
    h.sources[1].onerror();
    assert.equal(h.timers[1].ms, 2000);
    h.timers[1].fn();
    h.sources[2].onopen();
    await tick();
    h.sources[2].onerror();
    assert.equal(h.timers[2].ms, 1000);
  });

  test('an error and a failed fetch together schedule one reconnect', async () => {
    const h = harness({ fetchEvents: async () => { throw new Error('x'); } });
    feed.startFeed(h.deps);
    h.sources[0].onopen();
    h.sources[0].onerror();
    await tick();
    assert.equal(h.timers.length, 1);
  });

  test('stop closes the stream, cancels a pending retry and ignores late results', async () => {
    let resolve;
    const h = harness({ fetchEvents: () => new Promise((r) => (resolve = r)) });
    const stop = feed.startFeed(h.deps);
    h.sources[0].onopen();
    stop();
    assert.equal(h.sources[0].closed, true);
    resolve([ev(1)]);
    await tick();
    assert.equal(h.list.length, 0);

    const h2 = harness();
    const stop2 = feed.startFeed(h2.deps);
    await tick();
    h2.sources[0].onerror();
    stop2();
    assert.equal(h2.timers[0].cleared, true);
  });
});
