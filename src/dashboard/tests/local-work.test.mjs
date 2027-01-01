// Tests for lib/local-work.ts: "Work this PC could do" on the Costs page.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/local-work.ts', import.meta.url));
const nodeRequire = createRequire(modulePath);
const ts = nodeRequire('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(nodeRequire, compiled, compiled.exports);
const lib = compiled.exports;

const python = path => readFileSync(fileURLToPath(new URL(`../../${path}`, import.meta.url)), 'utf8');
const usd = n => `$${n.toFixed(2)}`;

test('knows every verdict the API gives', () => {
  const kinds = python('api/gpu_backlog_schemas.py').match(/verdict: Literal\[([^\]]+)\]/)[1];
  assert.deepEqual(Object.keys(lib.VERDICTS).sort(),
    [...kinds.matchAll(/"([^"]+)"/g)].map(m => m[1]).sort());
});

test('a mark, and what is behind it', () => {
  assert.equal(lib.markText(0.934), '93%');
  assert.equal(lib.markText(0), '0%');
  assert.equal(lib.markText(null), '—');
  const model = { model: 'm', verdict: 'testing', mark: 0.9, right: 4, rounds: 3, seconds: 6.2 };
  assert.equal(lib.detailText(model, 5), '4 of 5 right every time, 3 rounds, 6 s an answer');
  assert.equal(lib.detailText({ ...model, rounds: 1, seconds: null }, 5), '4 of 5 right every time, 1 round');
  assert.equal(lib.detailText({ ...model, rounds: 0 }, 5), 'no full round yet');
});

test('Claude has a mark only once it answered every sample', () => {
  assert.equal(lib.claudeText({ claude_mark: 1, claude_answers: 5, samples: 5 }), '100%');
  assert.equal(lib.claudeText({ claude_mark: null, claude_answers: 2, samples: 5 }), '2 of 5 answered');
  assert.equal(lib.claudeText({ claude_mark: null, claude_answers: 0, samples: 5 }), 'no answers');
  // Without one it never answered, and when the answers can't be read
  assert.equal(lib.claudeText({ claude_mark: 1, claude_answers: 4, samples: 5 }), '100% on 4 of 5');
  assert.equal(lib.claudeText({ claude_mark: null, claude_answers: null, samples: 5 }), 'can’t be read');
});

describe('the state', () => {
  const data = { on: true, hours: '1-6', last_at: null, last_done: [], last_stopped: null, last_notes: [] };
  const time = () => '2:10';

  test('says when it works and what the last round came to', () => {
    assert.match(lib.stateText({ ...data, on: false }, time), /^Off \(GPU_BACKLOG\)/);
    assert.equal(lib.stateText(data, time),
      'Works from 1:00 to 6:00 while nothing else wants the GPU. No round since APEX started.');
    assert.equal(lib.stateText({ ...data, last_at: 'x', last_done: ['notes on m'], last_stopped: 'the GPU is held' }, time),
      'Works from 1:00 to 6:00 while nothing else wants the GPU. Last round, 2:10: notes on m; stopped: the GPU is held.');
    assert.match(lib.stateText({ ...data, last_at: 'x', last_notes: ['m: timed out'] }, time),
      /Last round, 2:10: nothing done; m: timed out\.$/);
  });

  test('says what Claude cost, against its limits', () => {
    const claude = { on: true, model: 'c', tonight_usd: 0.1, total_usd: 0.25, night_limit_usd: 0.5, total_limit_usd: 2 };
    assert.equal(lib.claudeState(claude, usd), 'c is asked too: $0.10 of at most $0.50 tonight, $0.25 of at most $2.00 spent in all.');
    assert.equal(lib.claudeState({ ...claude, on: false }, usd),
      'Claude isn’t asked (GPU_BACKLOG_CLAUDE is off). $0.25 of at most $2.00 spent in all.');
    assert.match(lib.claudeState({ ...claude, total_usd: null }, usd), /can’t be read/);
  });
});
