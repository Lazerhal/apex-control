// Tests for lib/changes.ts: what was merged into a project, on its page.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/changes.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const source = readFileSync(modulePath, 'utf8');
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const { changeName, changeLink, changeFacts } = compiled.exports;

const change = (extra = {}) => ({
  commit: '4d4e0c6aa', number: 114, title: 'Ledger: one figure', merged_at: '2026-12-30T13:00:00Z',
  files: 12, files_read: 12, added: 340, deleted: 20, headline: 'Every page shows one cost', points: [],
  model: 'qwen3:14b', ...extra,
});

describe('matches the API', () => {
  test('the fields are those of ChangeSummary', () => {
    const python = readFileSync(
      fileURLToPath(new URL('../../scribe/diff_summary.py', import.meta.url)), 'utf8');
    const body = /class ChangeSummary\(BaseModel\):([\s\S]*?)@property/.exec(python)[1];
    const inApi = [...body.matchAll(/^ {4}(\w+): /gm)].map(m => m[1]);
    const type = /export type ProjectChange = \{([\s\S]*?)\n\};/.exec(source)[1];
    assert.deepEqual([...type.matchAll(/^ {2}(\w+): /gm)].map(m => m[1]), inApi);
    assert.deepEqual(Object.keys(change()).sort(), [...inApi].sort());
  });
});

describe('a change', () => {
  test('goes by its pull request, or else its commit', () => {
    assert.equal(changeName(change()), '#114');
    assert.equal(changeName(change({ number: null })), '4d4e0c6');
  });

  test('links to GitHub only when the repo is there', () => {
    for (const repo of ['https://github.com/a/b', 'https://github.com/a/b.git', 'https://github.com/a/b/',
      'a/b', 'git@github.com:a/b.git', 'https://www.GitHub.com/a/b', ' github.com/a/b ']) {
      assert.equal(changeLink(repo, change()), 'https://github.com/a/b/pull/114');
    }
    assert.equal(changeLink('https://github.com/a/b', change({ number: null })),
      'https://github.com/a/b/commit/4d4e0c6aa');
    for (const repo of [null, undefined, '', 'https://example.com/a/b', 'javascript:alert(1)', 'https://github.com/a',
      'git@gitlab.com:a/b.git', 'a/..', 'https://github.com/a/b/c']) {
      assert.equal(changeLink(repo, change()), null);
    }
  });

  test('says who summed it up, and from how much', () => {
    assert.equal(changeFacts(change()), '12 files, +340 −20. Summed up by qwen3:14b.');
    assert.equal(changeFacts(change({ files_read: 7 })), '12 files, +340 −20. Summed up from 7 of them by qwen3:14b.');
    assert.match(changeFacts(change({ files: 1, model: null })), /^1 file, .* Its own title: /);
  });
});
