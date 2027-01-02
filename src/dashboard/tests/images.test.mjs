// Tests for lib/images.ts: the Images page.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/images.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const images = compiled.exports;
const python = readFileSync(fileURLToPath(new URL('../../images.py', import.meta.url)), 'utf8');

const list = (extra = {}) => ({ on: true, waiting: 0, why_waiting: null, total: 0, stored_bytes: 0, images: [], ...extra });

test('the shapes and limits match src/images.py', () => {
  const shapes = python.match(/^SHAPES = \{([^}]*)\}/m)[1];
  assert.deepEqual(images.SHAPES.map(s => [s.key, s.width, s.height]),
    Array.from(shapes.matchAll(/"(\w+)": \((\d+), (\d+)\)/g), m => [m[1], Number(m[2]), Number(m[3])]));
  for (const name of ['MAX_PROMPT', 'MOST_AT_ONCE']) {
    assert.equal(images[name], Number(python.match(new RegExp(`^${name} = (\\d+)$`, 'm'))[1]));
  }
});

describe('the paths', () => {
  test('ask for one project or all, within the API limit', () => {
    assert.equal(images.imagesQuery({ project: 'all', limit: 24 }), '?limit=24');
    assert.equal(images.imagesQuery({ project: 'GGD', limit: 5000 }), '?limit=1000&project=GGD');
  });
  test('name the small copy or the whole image', () => {
    assert.equal(images.filePath('a', true), '/api/images/a/file?small=true');
    assert.equal(images.filePath('a', false), '/api/images/a/file');
  });
});

describe('the form', () => {
  test('needs words, and not too many', () => {
    assert.match(images.formError({ ...images.emptyForm, prompt: '  ' }), /Say what/);
    assert.match(images.formError({ ...images.emptyForm, prompt: 'x'.repeat(2001) }), /2000/);
    assert.equal(images.formError({ ...images.emptyForm, prompt: '🦌'.repeat(2000) }), null);
  });
  test('sends no project as none', () => {
    assert.deepEqual(images.payload({ ...images.emptyForm, prompt: ' A deer ' }),
      { prompt: 'A deer', project: null, shape: 'square', count: 1 });
  });
  test('fills in from an image', () => {
    assert.deepEqual(images.formOf({ prompt: 'A deer', shape: 'wide', project: { id: 'p', apex_id: 'X', key: 'GGD', name: 'n' } }),
      { prompt: 'A deer', project: 'GGD', shape: 'wide', count: 1 });
    assert.equal(images.formOf({ prompt: 'A deer', shape: 'wide', project: null }).project, '');
  });
});

describe('what the page says', () => {
  test('about the queue', () => {
    assert.equal(images.queueLine(list()), null);
    assert.equal(images.queueLine(list({ waiting: 1 })), '1 image to make.');
    assert.equal(images.queueLine(list({ waiting: 2, why_waiting: 'the GPU is held: Hunter is gaming' })),
      '2 images to make. Not now: the GPU is held: Hunter is gaming.');
    assert.match(images.queueLine(list({ on: false, waiting: 2 })), /once making images is on again/);
  });
  test('about sizes and projects', () => {
    assert.equal(images.megabytes(2_400_000), '2 MB');
    assert.equal(images.megabytes(3_210_000_000), '3.2 GB');
    assert.equal(images.projectLabel(null), 'no project');
    assert.equal(images.projectLabel({ key: null, apex_id: 'X-1' }), 'X-1');
  });
  test('when a call fails', () => {
    assert.equal(images.imageError('ask for it', 409, 'Too many wait'), 'Too many wait');
    assert.match(images.imageError('ask for it', 500, 'internal'), /Could not ask for it/);
    assert.match(images.imageError('ask for it', null, null), /Could not ask for it/);
  });
});

describe('the list, before it is read again', () => {
  const item = (id, key, status = 'waiting') => ({ id, status, project: key ? { id: 'p', apex_id: 'X', key, name: 'n' } : null });
  const before = list({ waiting: 1, total: 2, images: [item('b', 'GGD'), item('a', 'GGD', 'made')] });
  test('has what was asked for, the newest first and once', () => {
    const after = images.withAsked(before, [item('c', 'GGD'), item('d', 'GGD'), item('b', 'GGD')], 'GGD');
    assert.deepEqual(after.images.map(i => i.id), ['d', 'c', 'b', 'a']);
    assert.equal(after.total, 4);
  });
  test('counts nothing twice that a load brought before the answer', () => {
    const after = images.withAsked(before, [before.images[0], item('c', 'GGD')], 'GGD');
    assert.deepEqual([after.waiting, after.total, after.images.length], [before.waiting + 1, 3, 3]);
  });
  test('does not show what its filter hides, nor count it when a load may have done so', () => {
    const after = images.withAsked(before, [item('c', null)], 'GGD');
    assert.deepEqual([after.waiting, after.total, after.images.length], [1, 2, 2]);
    assert.equal(images.withAsked({ ...before, waiting: 0 }, [item('c', null), item('d', null)], 'GGD').waiting, 2);
    assert.equal(images.withAsked(before, [item('c', null)], 'all').images[0].id, 'c');
  });
  test('only a list that shows what was asked for ends the word about it', () => {
    assert.deepEqual([['all', ''], ['all', 'GGD'], ['GGD', 'GGD'], ['GGD', ''], ['GGD', 'DCL']]
      .map(([filter, project]) => images.shows(filter, project)), [true, true, true, false, false]);
  });
  test('loses what was deleted', () => {
    assert.deepEqual(images.withoutDeleted(before, 'b'), { ...before, waiting: 0, total: 1, images: [before.images[1]] });
    assert.equal(images.withoutDeleted(before, 'a').waiting, 1);
    assert.equal(images.withoutDeleted(before, 'gone'), before);
  });
});

test('a download is named as the API names it, and never by anything that could be a path', () => {
  assert.equal(images.fileName('inline; filename="a-deer-3fa2c1.png"', 'x'), 'a-deer-3fa2c1.png');
  assert.equal(images.fileName('inline; filename="../../a.png"', '3fa2c1d4'), 'image-3fa2c1.png');
  assert.equal(images.fileName(null, '3fa2c1d4'), 'image-3fa2c1.png');
});
