// Shows a page as its elements, without a browser: a small stand-in for React that keeps each
// component's state by its place on the page and runs its effects, until nothing changes any more.
// The page's own libraries are the real ones; only the API's answers are given.
import { readFileSync, existsSync } from 'node:fs';
import { createRequire } from 'node:module';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../', import.meta.url));
const ts = createRequire(join(root, 'package.json'))('typescript');

export class ApiError extends Error {
  constructor(status, detail = null) { super(`API error: ${status}`); this.status = status; this.detail = detail; }
}

// answer(path, init): what the API says; throw for a failure. hash: the part the address names
export async function open(path, answer, hash = '') {
  const cells = new Map(); // by the component's place: its hooks, in order
  let at = null;
  let changed = false;
  let effects = [];
  const asked = [];
  let seen = new Set();
  const hook = first => {
    const { place, n } = at;
    at.n++;
    seen.add(place);
    if (!cells.has(place)) cells.set(place, []);
    const mine = cells.get(place);
    if (!(n in mine)) mine[n] = first();
    return mine[n];
  };
  const moved = (was, is) => !was || !is || is.some((d, i) => !Object.is(d, was[i]));
  const react = {
    useState(first) {
      const cell = hook(() => {
        const made = { value: typeof first === 'function' ? first() : first };
        made.set = next => {
          const value = typeof next === 'function' ? next(made.value) : next;
          if (!Object.is(value, made.value)) { made.value = value; changed = true; }
        };
        return made;
      });
      return [cell.value, cell.set];
    },
    useRef: first => hook(() => ({ current: first })),
    useCallback(run, deps) {
      const cell = hook(() => ({}));
      if (moved(cell.deps, deps)) Object.assign(cell, { run, deps });
      return cell.run;
    },
    useEffect(run, deps) {
      const cell = hook(() => ({}));
      if (moved(cell.deps, deps)) effects.push(() => { cell.undo?.(); cell.deps = deps; cell.undo = run(); });
    },
  };
  const shown = { asked, scrolled: [], tree: null };
  // What watches a size, and what waits for a move: grow() and move(kind) bring them about
  const watching = new Set();
  const waiting = new Map();
  const timers = new Set(); // tick(): every timer that repeats comes round once
  class ResizeObserver {
    constructor(tell) { this.tell = tell; }
    observe() { watching.add(this); this.tell([{ contentRect: { width: 400 } }]); }
    disconnect() { watching.delete(this); }
  }
  shown.grow = () => [...watching].forEach(w => w.tell([{ contentRect: { width: 400 } }]));
  shown.tick = () => { [...timers].forEach(run => run()); return shown.settle(); };
  shown.move = kind => waiting.get(kind)?.();
  const jsx = (type, props, key) => ({ type, props, key });
  const stubs = {
    react,
    'react/jsx-runtime': { jsx, jsxs: jsx, Fragment: 'fragment' },
    'next/link': { default: 'a' },
    'next/navigation': { useRouter: () => ({ push() {} }) },
    '@/lib/api': { ApiError, apiFetch: async (url, init) => { asked.push([init?.method ?? 'GET', url, init?.body && JSON.parse(init.body)]); return answer(url, init); } },
  };
  const loaded = {};
  const load = file => {
    if (loaded[file]) return loaded[file].exports;
    const compiled = loaded[file] = { exports: {} };
    const { outputText } = ts.transpileModule(readFileSync(file, 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
    });
    const from = name => {
      if (stubs[name]) return stubs[name];
      const base = name.startsWith('@/') ? join(root, name.slice(2)) : join(dirname(file), name);
      return load([`${base}.ts`, `${base}.tsx`].find(existsSync));
    };
    new Function('require', 'module', 'exports', 'setInterval', 'clearInterval', 'setTimeout', 'clearTimeout', 'document', 'window', 'ResizeObserver', 'console', outputText)(
      from, compiled, compiled.exports, run => { timers.add(run); return run; }, run => timers.delete(run), () => 0, () => {}, { visibilityState: 'visible', getElementById: id => (all(shown.tree, n => n.props.id === id).length ? { parentElement: {}, scrollIntoView: () => shown.scrolled.push(id) } : null) }, { confirm: () => true, location: { hash }, addEventListener: (kind, run) => waiting.set(kind, run), removeEventListener: kind => waiting.delete(kind) }, ResizeObserver, { error() {} });
    return compiled.exports;
  };

  const expand = (node, place) => {
    if (Array.isArray(node)) return node.map((n, i) => expand(n, `${place}/${n?.key ?? i}`));
    if (!node?.props) return node;
    if (typeof node.type !== 'function') return { ...node, props: { ...node.props, children: expand(node.props.children, `${place}/${node.type}`) } };
    const mine = `${place}/${node.type.name}:${node.key ?? ''}`;
    const before = at;
    at = { place: mine, n: 0 };
    const made = node.type(node.props);
    at = before;
    return expand(made, mine);
  };
  const Page = load(join(root, path)).default;
  shown.settle = async () => {
    for (let round = 0; round < 50; round++) {
      changed = false;
      effects = [];
      seen = new Set();
      shown.tree = expand({ type: Page, props: {} }, '');
      // A component that is gone is forgotten, so one that comes back starts afresh
      for (const [place, hooks] of cells) {
        if (!seen.has(place)) { cells.delete(place); hooks.forEach(h => h.undo?.()); }
      }
      effects.forEach(run => run());
      for (let i = 0; i < 20; i++) await new Promise(setImmediate);
      if (!changed) return shown;
    }
    throw new Error('the page never settles');
  };
  shown.press = async name => { one(shown.tree, n => n.type === 'button' && words(n) === name).props.onClick(); return shown.settle(); };
  return shown.settle();
}

export const all = (node, match) => [node].flat(Infinity).flatMap(n => (n?.props
  ? [...(match(n) ? [n] : []), ...all(n.props.children ?? [], match)] : []));
export function one(node, match) {
  const found = all(node, match);
  if (found.length !== 1) throw new Error(`${found.length} found, not one`);
  return found[0];
}
// What is read there, without what is only for the eye
const text = node => [node].flat(Infinity).map(n => (typeof n === 'string' || typeof n === 'number' ? String(n)
  : n?.props && !n.props['aria-hidden'] ? text(n.props.children) : '')).join('');
export const words = node => text(node).replace(/\s+/g, ' ').trim();
// The made-up answers of the API itself (tests/test_page_answers.py keeps them as it gives them)
export const ANSWERS = JSON.parse(readFileSync(join(root, 'page-answers.json'), 'utf8')).answers;
