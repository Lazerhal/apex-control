// Tests for lib/integrations.ts: the Integrations page's labels, links, counts and filters.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/integrations.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const m = compiled.exports;

const py = path => readFileSync(fileURLToPath(new URL(`../../${path}`, import.meta.url)), 'utf8');

const github = (extra = {}) => ({
  state: 'ok', repo: 'Lazerhal/apex-control', url: 'https://github.com/Lazerhal/apex-control',
  default_branch: 'main', visibility: 'public', pushed_at: null, last_commit: null,
  commits_7d: 3, commits_7d_capped: false, ci: 'success', open_pr_count: 0, open_pr_count_capped: false, open_prs: [],
  checked_at: null, ok_at: null, error: null, ...extra,
});

const project = (key, gh = {}, services = []) => ({
  project: { id: `id-${key}`, apex_id: `APEX-${key}`, key, name: `${key} name` },
  github: github({ repo: `Lazerhal/${key.toLowerCase()}`, ...gh }),
  services,
});

const pr = n => ({ number: n, title: `pr ${n}`, author: 'x', draft: false, updated_at: null, ci: null, url: `https://github.com/a/b/pull/${n}` });

describe('the API and the page agree', () => {
  test('the same GitHub states as the schema', () => {
    const literal = py('api/schemas.py').match(/state: Literal\[([^\]]+)\]/)[1];
    const states = literal.split(',').map(s => s.trim().replace(/"/g, ''));
    assert.deepEqual([...states].sort(), [...m.GITHUB_STATES].sort());
    for (const s of m.GITHUB_STATES) {
      assert.ok(m.STATE_LABELS[s] && m.STATE_COLORS[s], s);
    }
  });

  test('the same CI states as the ingestor', () => {
    const literal = py('github_ingest.py').match(/CI_STATES = \(([^)]+)\)/)[1];
    const states = literal.split(',').map(s => s.trim().replace(/"/g, '')).filter(Boolean);
    assert.deepEqual([...states].sort(), Object.keys(m.CI_LABELS).sort());
    assert.deepEqual(Object.keys(m.CI_COLORS).sort(), Object.keys(m.CI_LABELS).sort());
  });

  test('the page is in the menu', () => {
    const sidebar = readFileSync(fileURLToPath(new URL('../components/sidebar.tsx', import.meta.url)), 'utf8');
    assert.match(sidebar, /href: '\/dashboard\/integrations'/);
  });
});

describe('safeLink', () => {
  test('keeps http and https', () => {
    assert.equal(m.safeLink('https://railway.app/project/x'), 'https://railway.app/project/x');
    assert.equal(m.safeLink('http://localhost:3000/'), 'http://localhost:3000/');
  });
  test('drops anything else', () => {
    for (const bad of [null, undefined, '', 'javascript:alert(1)', 'data:text/html,x', 'not a url', 'ftp://x/y', '//evil.com']) {
      assert.equal(m.safeLink(bad), null, String(bad));
    }
  });
});

describe('commitsLabel', () => {
  test('counts, with + when capped', () => {
    assert.equal(m.commitsLabel({ commits_7d: 0, commits_7d_capped: false }), '0 commits in 7 days');
    assert.equal(m.commitsLabel({ commits_7d: 1, commits_7d_capped: false }), '1 commit in 7 days');
    assert.equal(m.commitsLabel({ commits_7d: 12, commits_7d_capped: false }), '12 commits in 7 days');
    assert.equal(m.commitsLabel({ commits_7d: 100, commits_7d_capped: true }), '100+ commits in 7 days');
    assert.equal(m.commitsLabel({ commits_7d: null, commits_7d_capped: false }), null);
  });
});

describe('shownPrs', () => {
  test('lists up to the limit and counts the rest, also those not stored', () => {
    const g = github({ open_prs: [1, 2, 3, 4, 5, 6].map(pr), open_pr_count: 9 });
    const { shown, more } = m.shownPrs(g, 5);
    assert.deepEqual(shown.map(p => p.number), [1, 2, 3, 4, 5]);
    assert.equal(more, 4);
    assert.equal(m.shownPrs(github({ open_prs: [pr(1)], open_pr_count: null }), 5).more, 0);
    assert.equal(m.shownPrs(g, 5).moreCapped, false);
    assert.equal(m.shownPrs(github({ open_prs: [pr(1)], open_pr_count: 1000, open_pr_count_capped: true }), 5).moreCapped, true);
  });

  test('prsLabel says "at least" when capped', () => {
    assert.equal(m.prsLabel({ open_pr_count: 1, open_pr_count_capped: false }), '1 open PR');
    assert.equal(m.prsLabel({ open_pr_count: 3, open_pr_count_capped: false }), '3 open PRs');
    assert.equal(m.prsLabel({ open_pr_count: 1000, open_pr_count_capped: true }), '1000+ open PRs');
    assert.equal(m.prsLabel({ open_pr_count: null, open_pr_count_capped: false }), null);
  });

  test('ciLabel marks CI carried from an earlier read', () => {
    assert.equal(m.ciLabel('failure'), 'CI failing');
    assert.equal(m.ciLabel('failure', true), 'CI failing (last read)');
  });
});

describe('counts and filters', () => {
  const all = [
    project('APX', { open_pr_count: 3 }, [{ id: 's1', name: 'Railway' }]),
    project('GGD', { state: 'error', error: 'HTTP 502', ci: null }),
    project('DCL', { ci: 'failure', open_pr_count: 1 }, [{ id: 's2', name: 'Stripe' }, { id: 's3', name: 'Supabase' }]),
    project('VLF', { state: 'not_set', repo: null, ci: null, open_pr_count: null }),
    project('BAT', { state: 'stale' }),
  ];

  test('countIntegrations', () => {
    assert.deepEqual(m.countIntegrations(all), { projects: 5, connected: 2, problems: 2, failingCi: 1, needLook: 3, openPrs: 4, openPrsCapped: false, services: 3 });
    // Two projects on one repo: its PRs count once
    const shared = [project('APX', { open_pr_count: 3, repo: 'Lazerhal/apex-control' }), project('VLF', { open_pr_count: 3, repo: 'lazerhal/APEX-control' })];
    assert.equal(m.countIntegrations(shared).openPrs, 3);
    // One not read yet (no count) comes first: the other's count still counts
    const waiting = [project('APX', { state: 'waiting', open_pr_count: null, repo: 'Lazerhal/vlf' }), project('VLF', { open_pr_count: 3 })];
    assert.equal(m.countIntegrations(waiting).openPrs, 3);
    // Rows of one repo that differ: the newest good read's count and capped flag, in either order
    const pairs = [
      // read at the same time: the larger, capped if that one is
      [{ open_pr_count: 5 }, { open_pr_count: 7, open_pr_count_capped: true }, [7, true]],
      // same time, same count: capped if either is
      [{ open_pr_count: 3, ok_at: '2026-12-23T10:00:00Z' }, { open_pr_count: 3, open_pr_count_capped: true, ok_at: '2026-12-23T10:00:00Z' }, [3, true]],
      // an older 9 beside a newer 4: 4 (PRs were closed since)
      [{ open_pr_count: 9, ok_at: '2026-12-23T10:00:00Z' }, { open_pr_count: 4, ok_at: '2026-12-23T11:00:00Z' }, [4, false]],
      // an older capped 100 beside a newer exact 150: 150, not 150+
      [{ open_pr_count: 100, open_pr_count_capped: true, ok_at: '2026-12-23T10:00:00Z' }, { open_pr_count: 150, ok_at: '2026-12-23T11:00:00Z' }, [150, false]],
    ];
    for (const [x, y, want] of pairs) {
      const a = project('APX', { ...x, repo: 'Lazerhal/apex-control' });
      const b = project('VLF', { ...y, repo: 'Lazerhal/APEX-control' });
      for (const rows of [[a, b], [b, a]]) {
        const c = m.countIntegrations(rows);
        assert.deepEqual([c.openPrs, c.openPrsCapped], want);
      }
    }
    const many = [project('APX', { open_pr_count: 1000, open_pr_count_capped: true }), project('GGD', { open_pr_count: 2, repo: 'Lazerhal/ggd' })];
    assert.deepEqual([m.countIntegrations(many).openPrs, m.countIntegrations(many).openPrsCapped], [1002, true]);
    // A failed read that kept failing CI is one project to look at, not two
    const both = [project('GGD', { state: 'error', ci: 'failure' })];
    assert.equal(m.countIntegrations(both).needLook, 1);
    // partial CI: the check runs not read may have failed
    assert.equal(m.needsLook({ state: 'ok', ci: 'partial' }), true);
    assert.equal(m.needsLook({ state: 'ok', ci: 'unknown' }), false);
    assert.equal(m.filterProjects(both, 'problems').length, 1);
  });

  test('need a look: a failed or stale read, or failing CI', () => {
    assert.deepEqual(m.filterProjects(all, 'problems').map(p => p.project.key), ['GGD', 'DCL', 'BAT']);
    assert.deepEqual(m.filterProjects(all, 'connected').map(p => p.project.key), ['APX', 'DCL']);
    assert.equal(m.filterProjects(all, 'all').length, 5);
  });

  test('search finds names, keys, repos and services', () => {
    assert.deepEqual(m.filterProjects(all, 'all', 'stripe').map(p => p.project.key), ['DCL']);
    assert.deepEqual(m.filterProjects(all, 'all', 'vlf').map(p => p.project.key), ['VLF']);
    assert.deepEqual(m.filterProjects(all, 'all', 'lazerhal/dcl').map(p => p.project.key), ['DCL']);
    assert.deepEqual(m.filterProjects(all, 'problems', 'ggd name').map(p => p.project.key), ['GGD']);
  });
});

describe('githubNote', () => {
  test('says why there is no data', () => {
    assert.equal(m.githubNote(github(), true), null);
    assert.match(m.githubNote(github({ state: 'not_set' }), true), /No GitHub repo/);
    assert.match(m.githubNote(github({ state: 'unsupported' }), true), /not a GitHub repo/);
    assert.match(m.githubNote(github({ state: 'waiting' }), true), /next run/);
    assert.match(m.githubNote(github({ state: 'waiting' }), false), /GITHUB_INGEST=false/);
    assert.match(m.githubNote(github({ state: 'stale' }), true), /may not be running/);
    assert.equal(m.githubNote(github({ state: 'error', error: 'HTTP 502' }), true), 'Last read failed: HTTP 502');
    assert.equal(m.githubNote(github({ state: 'error' }), true), 'Last read failed.');
  });
});

describe('small helpers', () => {
  test('projectLabel, shortSha and ago', () => {
    assert.equal(m.projectLabel({ key: null, apex_id: 'PROD-002' }), 'PROD-002');
    assert.equal(m.projectLabel({ key: 'APX', apex_id: 'x' }), 'APX');
    assert.equal(m.shortSha('abcdef0123456789'), 'abcdef0');
    const now = Date.UTC(2026, 11, 23, 12);
    assert.equal(m.ago(null, now), 'date unknown');
    assert.equal(m.ago(new Date(now - 30_000).toISOString(), now), 'just now');
    assert.equal(m.ago(new Date(now - 5 * 60_000).toISOString(), now), '5 min ago');
    assert.equal(m.ago(new Date(now - 3 * 3600_000).toISOString(), now), '3 h ago');
    assert.equal(m.ago(new Date(now - 49 * 3600_000).toISOString(), now), '2 d ago');
  });
});
