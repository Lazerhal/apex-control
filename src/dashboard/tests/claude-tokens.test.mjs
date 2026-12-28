// Tests for lib/claude-tokens.ts: Claude Code's tokens on the Costs page.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/claude-tokens.ts', import.meta.url));
const nodeRequire = createRequire(modulePath);
const ts = nodeRequire('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(nodeRequire, compiled, compiled.exports);
const lib = compiled.exports;

const rules = readFileSync(fileURLToPath(new URL('../../ledger/rules.py', import.meta.url)), 'utf8');

const tokens = (total, extra = {}) => ({ input: 0, output: 0, cache_read: total, cache_creation: 0, total, ...extra });
const NOW = Date.parse('2026-12-28T12:00:00Z');

const data = (extra = {}) => ({
  days: 30, since: '2026-11-28T12:00:00Z', timezone: 'America/Chicago',
  logs_state: { on: true, folders: ['/home/h/.claude/projects'], files: 4, last_scan_at: '2026-12-28T11:50:00Z', newest_at: null },
  live_state: { on: true, newest_at: null, received_at: '2026-12-28T11:59:30Z' },
  totals: { logs: tokens(0), live: tokens(0) }, projects: [], origins: [], by_day: [], models: [],
  sessions: [], session_count: 0, check: { both: 0, logs_only: 0, live_only: 0, differ: 0 }, ...extra,
});

describe('tokenCount', () => {
  test('rounds to k, M and B, and shows a dash for none', () => {
    assert.equal(lib.tokenCount(0), '—');
    assert.equal(lib.tokenCount(null), '—');
    assert.equal(lib.tokenCount(980), '980');
    assert.equal(lib.tokenCount(1000), '1k');
    assert.equal(lib.tokenCount(450_400), '450.4k');
    assert.equal(lib.tokenCount(12_340_000), '12.3M');
    assert.equal(lib.tokenCount(2_000_000_000), '2B');
  });
});

describe('origins', () => {
  test('every kind of run in src/ledger/rules.py has a label', () => {
    const match = rules.match(/^CLAUDE_ORIGINS\s*=\s*\(([^)]*)\)/m);
    assert.ok(match, 'CLAUDE_ORIGINS not found');
    for (const [, name] of match[1].matchAll(/"([^"]+)"/g)) assert.ok(lib.ORIGIN_LABELS[name], name);
  });

  test("a launch's own label is shown as it is", () => {
    assert.equal(lib.originLabel('worker'), 'Forge worker');
    assert.equal(lib.originLabel('duet'), 'duet');
  });
});

describe('sourceNotes', () => {
  test('both sources working', () => {
    assert.deepEqual(lib.sourceNotes(data(), NOW), [
      { text: 'Session logs: 4 files, last read 10 min ago.', tone: 'ok' },
      { text: 'Live metrics: last received just now.', tone: 'ok' },
    ]);
  });

  test('says what to set when a source is off or silent', () => {
    const notes = lib.sourceNotes(data({
      logs_state: { on: true, folders: [], files: 0, last_scan_at: null, newest_at: null },
      live_state: { on: false, newest_at: null, received_at: null },
    }), NOW);
    assert.equal(notes[0].tone, 'warning');
    assert.match(notes[0].text, /CLAUDE_USAGE_LOGS/);
    assert.match(notes[1].text, /APEX_CLAUDE_OTEL_KEY/);
    const silent = lib.sourceNotes(data({ live_state: { on: true, newest_at: null, received_at: null } }), NOW);
    assert.equal(silent[1].tone, 'warning');
  });
});

describe('checkText', () => {
  test('counts sessions in one source or both', () => {
    assert.equal(lib.checkText({ both: 3, logs_only: 1, live_only: 0, differ: 0 }), 'Sessions: 3 in both, 1 only in the logs, all agree.');
    assert.equal(lib.checkText({ both: 2, logs_only: 0, live_only: 2, differ: 1 }), 'Sessions: 2 in both, 2 only live, 1 differ by more than 5%.');
    assert.equal(lib.checkText({ both: 0, logs_only: 0, live_only: 0, differ: 0 }), 'Sessions: 0 in both.');
  });
});

describe('dayBars', () => {
  test('each day as a share of the busiest, by the larger source', () => {
    const bars = lib.dayBars([
      { day: '2026-12-26', logs: tokens(100), live: tokens(50) },
      { day: '2026-12-27', logs: tokens(0), live: tokens(400) },
    ]);
    assert.deepEqual(bars, [
      { day: '2026-12-26', tokens: 100, share: 0.25 },
      { day: '2026-12-27', tokens: 400, share: 1 },
    ]);
    assert.deepEqual(lib.dayBars([]), []);
  });
});
