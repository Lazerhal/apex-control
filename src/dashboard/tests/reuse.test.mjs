// Tests for lib/reuse.ts: the Reuse page's filters and its add and edit form.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/reuse.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const reuse = compiled.exports;

const APX = { id: 'p1', apex_id: 'SAAS-001', key: 'APX', name: 'APEX' };
const GGD = { id: 'p2', apex_id: 'CONT-001', key: 'GGD', name: 'GearGame Daily' };

const asset = (extra = {}) => ({
  id: 'a1', name: 'Auth helper', type: 'code', description: 'JWT login', source_project: APX,
  repo_path: 'src/auth.py', repo_url: null, used_by: [], used_by_gone: 0, tags: ['auth'],
  quality_score: null, last_validated: null, path_missing: false, found_in: [], created_at: null,
  updated_at: null, ...extra,
});

const schemas = readFileSync(fileURLToPath(new URL('../../api/schemas.py', import.meta.url)), 'utf8');
const pyTuple = (name) => {
  const match = schemas.match(new RegExp(`^${name}\\s*=\\s*\\(([^)]*)\\)`, 'm'));
  assert.ok(match, `${name} not found in src/api/schemas.py`);
  return [...match[1].matchAll(/"([^"]+)"/g)].map(m => m[1]);
};
const pyNumber = (name) => Number(schemas.match(new RegExp(`^${name}\\s*=\\s*(\\d+)`, 'm'))[1]);

describe('matches the API', () => {
  test('types and limits are those in src/api/schemas.py', () => {
    assert.deepEqual(reuse.TYPES, pyTuple('REUSE_TYPES'));
    assert.equal(reuse.MAX_TAGS, pyNumber('REUSE_MAX_TAGS'));
    assert.equal(reuse.MAX_USED_BY, pyNumber('REUSE_MAX_USED_BY'));
  });
});

describe('filterAssets', () => {
  const list = [
    asset(),
    asset({ id: 'a2', name: 'Prompt pack', type: 'prompt', source_project: null, repo_path: null, used_by: [GGD], tags: ['seo'] }),
  ];

  test('by type, by project (source or user) and by words', () => {
    assert.deepEqual(reuse.filterAssets(list, {}).map(a => a.id), ['a1', 'a2']);
    assert.deepEqual(reuse.filterAssets(list, { type: 'prompt' }).map(a => a.id), ['a2']);
    assert.deepEqual(reuse.filterAssets(list, { project: 'APX' }).map(a => a.id), ['a1']);
    assert.deepEqual(reuse.filterAssets(list, { project: 'GGD' }).map(a => a.id), ['a2']);
    assert.deepEqual(reuse.filterAssets(list, { search: 'SEO pack' }).map(a => a.id), ['a2']);
    assert.deepEqual(reuse.filterAssets(list, { search: 'auth.py' }).map(a => a.id), ['a1']);
    assert.deepEqual(reuse.filterAssets(list, { type: 'all', project: 'all', search: ' ' }).length, 2);
  });

  test('projects and counts', () => {
    assert.deepEqual(reuse.projectOptions(list), ['APX', 'GGD']);
    assert.deepEqual(reuse.countByType(list), { code: 1, prompt: 1 });
  });

  test('a project that has its own version counts too', () => {
    const DCL = { id: 'p3', apex_id: 'SAAS-002', key: 'DCL', name: 'Cut lists' };
    const found = [asset({ found_in: [
      { project: APX, places: [{ path: 'src/auth.py', url: null }], more: 0 },
      { project: DCL, places: [{ path: 'server/session.js', url: null }], more: 2 }] })];
    assert.deepEqual(reuse.projectOptions(found), ['APX', 'DCL']);
    assert.equal(reuse.filterAssets(found, { project: 'DCL' }).length, 1);
    assert.equal(reuse.filterAssets(found, { project: 'GGD' }).length, 0);
    assert.equal(reuse.filterAssets(found, { search: 'session.js' }).length, 1);
  });
});

describe('checkLines', () => {
  test('says which projects were looked through, and why the others were not', () => {
    assert.deepEqual(reuse.checkLines([]), []);
    assert.deepEqual(reuse.checkLines([
      { project: APX, checked: '2026-12-30', refused: null },
      { project: GGD, checked: '2026-12-29', refused: null },
      { project: { ...APX, key: null }, checked: null, refused: 'it has no checkout on this PC' },
      { project: { ...APX, key: 'DCL' }, checked: '2026-12-01', refused: 'gone' },
    ]), [
      'Looked through on 2026-12-29: APX, GGD',
      'Not looked through: SAAS-001 (it has no checkout on this PC), DCL (gone; last on 2026-12-01)',
    ]);
  });
});

describe('the form', () => {
  test('an entry round-trips through the form', () => {
    const a = asset({ used_by: [GGD], tags: ['auth', 'jwt'], quality_score: 4, last_validated: '2026-12-20' });
    const form = reuse.formOf(a);
    assert.equal(form.used_by, 'GGD');
    assert.equal(form.tags, 'auth, jwt');
    assert.deepEqual(reuse.bodyOf(form), { body: {
      name: 'Auth helper', type: 'code', description: 'JWT login', source_project: 'APX',
      repo_path: 'src/auth.py', used_by: ['GGD'], tags: ['auth', 'jwt'], quality_score: 4,
      last_validated: '2026-12-20',
    } });
  });

  test('keys and tags are cleaned', () => {
    assert.deepEqual(reuse.splitKeys(' ggd, dcl  GGD,,'), ['GGD', 'DCL']);
    assert.deepEqual(reuse.splitTags(' Auth, auth , ,JWT'), ['auth', 'jwt']);
    const { body } = reuse.bodyOf({ ...reuse.emptyForm(), name: ' x ', description: ' d ', source_project: 'apx' });
    assert.equal(body.name, 'x');
    assert.equal(body.source_project, 'APX');
    assert.equal(body.repo_path, null);
    assert.equal(body.quality_score, null);
  });

  test('plain mistakes are caught before sending', () => {
    const base = { ...reuse.emptyForm(), name: 'x', description: 'd' };
    assert.ok('body' in reuse.bodyOf(base));
    for (const [change, words] of [
      [{ name: ' ' }, /name/], [{ description: '' }, /what it is/], [{ type: 'rocket' }, /type/],
      [{ used_by: 'GGD, toolong' }, /TOOLONG/], [{ source_project: 'x1' }, /X1/],
      [{ quality_score: '7' }, /1 to 5/], [{ last_validated: 'soon' }, /date/],
      [{ tags: 'a'.repeat(41) }, /40/],
    ]) {
      const result = reuse.bodyOf({ ...base, ...change });
      assert.ok('error' in result, JSON.stringify(change));
      assert.match(result.error, words);
    }
  });

  test('an edit sends only what changed', () => {
    const base = reuse.formOf(asset({ source_project: { ...APX, key: null }, used_by: [GGD] }));
    // A source with no key shows by its APEX id, stays while the field reads it, and clears
    assert.equal(base.source_project, 'SAAS-001');
    assert.deepEqual(reuse.patchOf(base, base), { body: {} });
    assert.deepEqual(reuse.patchOf(base, { ...base, source_project: '' }), { body: { source_project: null } });
    assert.deepEqual(reuse.patchOf(base, { ...base, source_project: 'ggd' }), { body: { source_project: 'GGD' } });
    assert.deepEqual(reuse.patchOf(base, { ...base, name: 'Auth kit' }), { body: { name: 'Auth kit' } });
    assert.deepEqual(reuse.patchOf(base, { ...base, used_by: 'ggd, APX' }), { body: { used_by: ['GGD', 'APX'] } });
    assert.deepEqual(reuse.patchOf(base, { ...base, tags: 'AUTH' }), { body: {} }); // same tag, cleaned
    assert.deepEqual(reuse.patchOf(base, { ...base, quality_score: '2' }), { body: { quality_score: 2 } });
    assert.ok('error' in reuse.patchOf(base, { ...base, name: '' }));
    // A stored value the form would refuse is left alone while another field is edited
    const odd = { ...base, tags: 'x'.repeat(41) };
    assert.deepEqual(reuse.patchOf(odd, { ...odd, quality_score: '4' }), { body: { quality_score: 4 } });
    assert.ok('error' in reuse.patchOf(odd, { ...odd, tags: 'y'.repeat(41) }));
  });

  test('paths and errors', () => {
    assert.equal(reuse.assetPath(), '/api/reuse');
    assert.equal(reuse.assetPath('a/1'), '/api/reuse/a%2F1');
    assert.match(reuse.saveError(404, null), /no longer there/);
    assert.equal(reuse.saveError(422, 'No live project with key ZZZ'), 'No live project with key ZZZ');
    assert.equal(reuse.saveError(500, null), 'Could not save the entry.');
  });

  test('a suggestion shows its reasons and evidence', () => {
    assert.deepEqual(reuse.reasonsOf({ rationale: 'In its words.\n\nGGD has none.\n' }), ['In its words.', 'GGD has none.']);
    assert.deepEqual(reuse.evidenceOf({ supporting_signals: ['Where it lives: APX', 'Work: x', 'Source: oracle reuse entry 1'] }),
      ['Where it lives: APX', 'Work: x']);
    assert.deepEqual(reuse.evidenceOf({ supporting_signals: null }), []);
  });

  test('the effort words are the ones the API side uses', () => {
    const rules = readFileSync(new URL('../../reuse/match.py', import.meta.url), 'utf8');
    const line = rules.match(/EFFORT_WORDS = (\{.*\})/)[1];
    assert.deepEqual(reuse.EFFORT_WORDS, JSON.parse(line));
  });
});

describe('the line over the registry', () => {
  test('counts the entries and how far they reach, and leaves out what is none', () => {
    const found = [APX, GGD].map(project => ({ project, places: [], more: 0 }));
    assert.equal(reuse.summaryLine([asset()]), '1 entry');
    assert.equal(reuse.summaryLine([asset({ found_in: found, used_by: [GGD] }), asset({ found_in: found.slice(1) })]),
      '2 entries · 1 found in several projects · 1 used by another project');
  });
});
