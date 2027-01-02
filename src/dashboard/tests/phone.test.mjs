// Tests for the dashboard on a phone: components/sidebar.tsx, where the menu folds away, and the rule
// that nothing on a page is wider than the screen unless it scrolls by itself.
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../', import.meta.url));
const read = path => readFileSync(root + path, 'utf8');
const ts = createRequire(root + 'package.json')('typescript');
const { outputText } = ts.transpileModule(read('components/sidebar.tsx'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
});

// The menu as its elements, with a stand-in for React, the router and the browser's dialog. log: what
// happened, in order. logout: what the API does when asked. turn(wide): the screen gets wide or narrow. go(path): another page is shown
function sidebar(logout = async () => {}) {
  const log = [];
  const dialog = { open: false, showModal() { this.open = true; log.push('open'); }, close() { if (this.open) { this.open = false; log.push('close'); } } };
  let pathname = '/dashboard';
  let effects = [];
  const states = [];
  let hook = 0;
  const queries = [];
  const useState = first => {
    const i = hook++;
    if (!(i in states)) states[i] = first;
    return [states[i], value => { states[i] = value; }];
  };
  const element = (type, props) => (typeof type === 'function' ? type(props) : { type, props });
  const modules = {
    react: { useState, useRef: () => ({ current: dialog }), useEffect: (run, deps) => effects.push({ run, deps }) },
    'react/jsx-runtime': { jsx: element, jsxs: element, Fragment: 'fragment' },
    'next/navigation': { useRouter: () => ({ push: to => log.push(to), replace: to => log.push(to) }), usePathname: () => pathname },
    '@/lib/api': { api: { logout: async () => { await logout(); log.push('logout'); } } },
  };
  const window = { matchMedia: query => {
    const wide = { query, matches: false, listeners: new Set(), addEventListener: (_, f) => wide.listeners.add(f), removeEventListener: (_, f) => wide.listeners.delete(f) };
    queries.push(wide);
    return wide;
  } };
  const localStorage = { removeItem: key => log.push(`forget ${key}`) };
  const compiled = { exports: {} };
  new Function('require', 'module', 'exports', 'window', 'localStorage', 'console', outputText)(name => modules[name], compiled, compiled.exports, window, localStorage, { error() {} });

  const last = [];
  const undo = [];
  const show = () => {
    effects = [];
    hook = 0;
    const tree = compiled.exports.default();
    effects.forEach(({ run, deps }, i) => {
      if (!last[i] || deps.some((d, n) => d !== last[i][n])) { undo[i]?.(); undo[i] = run(); last[i] = deps; }
    });
    return tree;
  };
  return {
    log, dialog, queries, tree: show(),
    go(path) { pathname = path; return show(); },
    turn(wide) { queries.forEach(q => { q.matches = wide; q.listeners.forEach(f => f()); }); },
    leave() { undo.forEach(f => f?.()); },
  };
}

const all = (node, match) => [node].flat(Infinity).flatMap(n => (n?.props
  ? [...(match(n) ? [n] : []), ...all(n.props.children ?? [], match)] : []));
const one = (node, match) => { const found = all(node, match); assert.equal(found.length, 1); return found[0]; };
const words = node => [node].flat(Infinity).map(n => (typeof n === 'string' ? n : n?.props && !n.props['aria-hidden'] ? words(n.props.children) : '')).join('').trim();
const phoneMenu = tree => one(tree, n => n.type === 'dialog');
const button = (node, name) => one(node, n => n.type === 'button' && (n.props['aria-label'] ?? words(n)) === name);

describe('the menu on a phone', () => {
  test('has the same pages as the one beside the page, and Sign out', () => {
    const { tree } = sidebar();
    const names = part => all(part, n => n.type === 'button').map(n => n.props['aria-label'] ?? words(n));
    const beside = names(one(tree, n => n.type === 'aside'));
    assert.ok(beside.includes('Costs') && beside.includes('Sign out'));
    assert.deepEqual(names(phoneMenu(tree)), ['Close menu', ...beside]);
  });

  test('opens over the page from the bar, and says what it is', () => {
    const { tree, dialog } = sidebar();
    assert.equal(dialog.open, false);
    const open = button(one(tree, n => n.type === 'header'), 'Open menu');
    assert.equal(open.props['aria-haspopup'], 'dialog');
    open.props.onClick();
    assert.equal(dialog.open, true);
    assert.equal(phoneMenu(tree).props['aria-label'], 'Menu');
  });

  test('closes on a picked page, also the one already shown, and then goes there', () => {
    for (const [name, href] of [['Costs', '/dashboard/costs'], ['Portfolio', '/dashboard']]) {
      const { tree, dialog, log } = sidebar();
      dialog.showModal();
      button(phoneMenu(tree), name).props.onClick();
      assert.deepEqual(log, ['open', 'close', href]);
    }
  });

  test('closes on its button and on a press outside it, not on one inside', () => {
    const { tree, dialog } = sidebar();
    const menu = phoneMenu(tree);
    dialog.showModal();
    menu.props.onClick({ target: {}, currentTarget: dialog });
    assert.equal(dialog.open, true);
    menu.props.onClick({ target: dialog, currentTarget: dialog });
    assert.equal(dialog.open, false);
    dialog.showModal();
    button(menu, 'Close menu').props.onClick();
    assert.equal(dialog.open, false);
  });

  test('never stays open, unseen, over another page or on a wide screen', () => {
    const shown = sidebar();
    shown.dialog.showModal();
    shown.go('/dashboard');
    shown.turn(false);
    assert.equal(shown.dialog.open, true);
    shown.go('/dashboard/tasks');
    assert.equal(shown.dialog.open, false);
    shown.dialog.showModal();
    shown.turn(true);
    assert.equal(shown.dialog.open, false);
    shown.leave();
    assert.equal(shown.queries[0].listeners.size, 0);
  });

  test('signs out, and says so when that failed instead of looking signed out', async () => {
    const fine = sidebar();
    await button(phoneMenu(fine.tree), 'Sign out').props.onClick();
    assert.deepEqual(fine.log, ['logout', 'forget apex_token', '/login']);
    const down = sidebar(async () => { throw new Error('API error: 502'); });
    const alerts = tree => all(tree, n => n.props.role === 'alert').map(words);
    assert.deepEqual(alerts(down.tree), []);
    await button(phoneMenu(down.tree), 'Sign out').props.onClick();
    assert.deepEqual(down.log, []);
    // In both menus, so turning the phone doesn't take it away
    assert.deepEqual(alerts(down.go('/dashboard')), Array(2).fill('Could not sign you out. Try again in a moment.'));
  });

  test('marks the page shown, for screen readers too', () => {
    const marked = tree => all(phoneMenu(tree), n => n.props['aria-current'] === 'page').map(words);
    const shown = sidebar();
    assert.deepEqual(marked(shown.tree), ['Portfolio']);
    assert.deepEqual(marked(shown.go('/dashboard/tasks')), ['Tasks']);
  });

  test('swaps the two menus at one width, the same in the code and the styles', () => {
    const width = Number(sidebar().queries[0].query.match(/^\(min-width: (\d+)px\)$/)[1]);
    const css = read('app/globals.css');
    const [, from, phone] = css.match(/@media \(width < (\d+)px\) \{([\s\S]*)\n\}/);
    assert.equal(Number(from), width);
    assert.match(phone, /\.side-menu \{ display: none; \}/);
    assert.match(phone, /\.phone-bar \{[^}]*display: flex;/);
    assert.match(css, /\n\.phone-bar \{ display: none; \}/);
    // Shown only while it is open, or it would lie over every page
    assert.match(css, /\.phone-menu\[open\] \{ display: flex; \}/);
    assert.doesNotMatch(css.match(/\n\.phone-menu \{[^}]*\}/)[0], /display/);
  });
});

describe('the pages on a phone', () => {
  const pages = ['app/dashboard', 'components'].flatMap(folder => readdirSync(root + folder, { recursive: true })
    .filter(name => name.endsWith('.tsx')).map(name => `${folder}/${name}`));
  // What is left inside a card on the narrowest phone, 320px: less than that needs no care
  const ROOM = 250;

  test('have no columns that are wider than the screen', () => {
    assert.ok(pages.length > 20);
    for (const page of pages) {
      for (const [, quote, columns] of read(page).matchAll(/gridTemplateColumns:\s*(?:(['"])(.*?)\1)?/g)) {
        // What is put together as it runs can't be read here
        assert.ok(quote, `${page}: write gridTemplateColumns as one plain string, or give it a class in app/globals.css`);
        const px = Array.from(columns.replace(/min\(\d+px, 100%\)/g, '').matchAll(/(\d+)px/g), m => Number(m[1]));
        assert.ok(px.reduce((sum, n) => sum + n, 0) <= ROOM,
          `${page}: "${columns}" is wider than a phone; use minmax(min(${px[0]}px, 100%), 1fr), or a class with its own columns for a phone`);
      }
    }
  });

  test('have nothing with a set width wider than the screen', () => {
    for (const page of pages) {
      for (const [whole, px] of read(page).matchAll(/\b(?:width|minWidth|flexBasis): ['"]?(\d+)(?:px)?['"]?(?=[,\s}])/g)) {
        assert.ok(Number(px) <= ROOM, `${page}: "${whole}" is wider than a phone`);
      }
    }
  });

  test('have each table in a box that scrolls sideways', () => {
    for (const page of pages) {
      const lines = read(page).split('\n');
      lines.forEach((line, i) => {
        if (/<table\b/.test(line)) assert.match(lines[i - 1], /overflowX: 'auto'/, `${page}:${i + 1}: put the table in <div style={{ overflowX: 'auto' }}>`);
      });
    }
  });
});
