// Tests for the login error message and for how apiFetch reports a blocked login.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { afterEach, describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

function load(rel) {
  const path = fileURLToPath(new URL(rel, import.meta.url));
  const require = createRequire(path);
  const ts = require('typescript');
  const { outputText } = ts.transpileModule(readFileSync(path, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  const compiled = { exports: {} };
  new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
  return compiled.exports;
}

const { loginErrorMessage } = load('../lib/login-error.ts');
const { apiFetch, ApiError } = load('../lib/api.ts');
const realFetch = globalThis.fetch;
afterEach(() => { globalThis.fetch = realFetch; });

describe('loginErrorMessage', () => {
  test('says how many minutes to wait, rounding up', () => {
    assert.equal(loginErrorMessage({ status: 429, retryAfter: 600 }), 'Too many attempts. Try again in 10 minutes.');
    assert.equal(loginErrorMessage({ status: 429, retryAfter: 601 }), 'Too many attempts. Try again in 11 minutes.');
    assert.equal(loginErrorMessage({ status: 429, retryAfter: 900 }), 'Too many attempts. Try again in 15 minutes.');
  });
  test('uses the singular for one minute, including under a minute', () => {
    assert.equal(loginErrorMessage({ status: 429, retryAfter: 60 }), 'Too many attempts. Try again in 1 minute.');
    assert.equal(loginErrorMessage({ status: 429, retryAfter: 1 }), 'Too many attempts. Try again in 1 minute.');
  });
  test('still explains a block when the wait is unknown', () => {
    assert.equal(loginErrorMessage({ status: 429, retryAfter: null }), 'Too many attempts. Try again in a few minutes.');
  });
  test('other failures stay "Invalid credentials"', () => {
    assert.equal(loginErrorMessage({ status: 401 }), 'Invalid credentials');
    assert.equal(loginErrorMessage(new Error('network')), 'Invalid credentials');
    assert.equal(loginErrorMessage(null), 'Invalid credentials');
  });
});

describe('apiFetch', () => {
  const reply = (status, headers = {}) => {
    globalThis.fetch = async () => new Response('{}', { status, headers });
  };
  test('a 429 carries the status and the retry-after seconds', async () => {
    reply(429, { 'retry-after': '540' });
    const err = await apiFetch('/auth/login').catch((e) => e);
    assert.ok(err instanceof ApiError);
    assert.equal(err.status, 429);
    assert.equal(err.retryAfter, 540);
    assert.equal(loginErrorMessage(err), 'Too many attempts. Try again in 9 minutes.');
  });
  test('a 429 without a usable retry-after has none', async () => {
    reply(429, { 'retry-after': 'soon' });
    assert.equal((await apiFetch('/x').catch((e) => e)).retryAfter, null);
    reply(429);
    assert.equal((await apiFetch('/x').catch((e) => e)).retryAfter, null);
  });
  test("an error carries the API's detail when it gave one as text", async () => {
    globalThis.fetch = async () => new Response('{"detail": "A-3 is approved"}', { status: 409 });
    assert.equal((await apiFetch('/x').catch((e) => e)).detail, 'A-3 is approved');
    globalThis.fetch = async () => new Response('{"detail": [{"msg": "x"}]}', { status: 422 });
    assert.equal((await apiFetch('/x').catch((e) => e)).detail, null);
    globalThis.fetch = async () => new Response('<html>', { status: 500 });
    assert.equal((await apiFetch('/x').catch((e) => e)).detail, null);
  });
});
