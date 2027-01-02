// Tests for the Nexus map: lib/nexus.ts (what is new, when 3D runs, the words, the live updates) and the
// the scene of lib/nexus-scene.ts: its places, and that it draws only when something changed. What the
// graphics card makes of it needs a browser and isn't tested here.
import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';
import * as THREE from 'three';

const root = fileURLToPath(new URL('..', import.meta.url));
const ts = createRequire(root + 'package.json')('typescript');
function load(file, modules = {}) {
  const { outputText } = ts.transpileModule(readFileSync(`${root}lib/${file}`, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  const compiled = { exports: {} };
  new Function('require', 'module', 'exports', outputText)((name) => modules[name], compiled, compiled.exports);
  return compiled.exports;
}
const nexus = load('nexus.ts', { './event-feed': load('event-feed.ts') });
const scene = load('nexus-scene.ts', { three: THREE, './nexus': nexus });

const mod = (id, extra = {}) => ({ id, name: id[0].toUpperCase() + id.slice(1), about: '', state: 'fine', words: '', events: 0, waiting: 0, last_at: null, ...extra });
const project = (key, extra = {}) => ({ id: `project:${key}`, key, name: `The ${key}`, color: 0, state: 'fine', words: '', events: 0, waiting: 0, last_at: null, ...extra });
const link = (sender, receiver, count = 1, errors = 0, extra = {}) => ({ sender, receiver, count, errors, last_at: '2027-01-01T00:00:00Z', last_what: 'x', lately: {}, running: false, ...extra });
const trip = (seq, sender = 'core', extra = {}) => ({ seq, at: '2027-01-01T00:00:00Z', sender, receiver: 'oracle', project: null, what: 'job completed', ok: true, ...extra });
const numbers = { waiting: 0, building: 0, queued: 0, jobs: 0, hour: 0, day: 0, errors: 0, gpu_pct: null, gpu_c: null, cpu_pct: null, memory_pct: null };
const mapOf = (extra = {}) => ({
  hours: 24, seq: 0, pace: { level: 'full', why: '' }, modules: [mod('core'), mod('oracle'), mod('hermes')], projects: [], projects_left_out: 0,
  waiting: [], links: [], recent: [], ...extra, numbers: { ...numbers, ...extra.numbers },
});

describe('newTrips', () => {
  test('nothing travels on the first answer: it happened before you looked', () => {
    assert.deepEqual(nexus.newTrips(null, mapOf({ recent: [trip(2), trip(1)] })), []);
  });
  test('only what was not there before, oldest first', () => {
    const found = nexus.newTrips(new Set([1, 2]), mapOf({ recent: [trip(4), trip(3), trip(2), trip(1)] }));
    assert.deepEqual(found.map(t => t.seq), [3, 4]);
  });
  test("a module's own work, or one that names nobody, goes nowhere", () => {
    assert.deepEqual(nexus.newTrips(new Set(), mapOf({ recent: [trip(1, null)] })), []);
  });
  test("a module's own work on a project goes to that project", () => {
    assert.equal(nexus.newTrips(new Set(), mapOf({ recent: [trip(1, null, { project: 'project:EXS' })] })).length, 1);
  });
});

describe('drawing', () => {
  const full = { level: 'full', why: '' };
  const off = { level: 'off', why: 'Hunter is gaming' };
  const still = { level: 'still', why: 'the PC is in use' };
  const device = { lessMotion: false, problem: null };
  const no = { busy: false, motion: false };
  test('moves when nothing is in the way', () => {
    assert.deepEqual(nexus.drawing(full, device, no), { show: true, moving: true, note: '', offer: null });
  });
  test('a game takes the 3D away, and says so', () => {
    const d = nexus.drawing(off, device, no);
    assert.deepEqual([d.show, d.moving, d.offer], [false, false, 'busy']);
    assert.match(d.note, /Hunter is gaming/);
  });
  test('shown anyway during a game, it still stands still', () => {
    const d = nexus.drawing(off, device, { busy: true, motion: false });
    assert.deepEqual([d.show, d.moving], [true, false]);
  });
  test('a busy card: shown, but nothing travels', () => {
    const d = nexus.drawing(still, device, no);
    assert.deepEqual([d.show, d.moving], [true, false]);
    assert.match(d.note, /the PC is in use/);
  });
  test('less motion: the list, and a still map when asked for', () => {
    assert.deepEqual([nexus.drawing(full, { ...device, lessMotion: true }, no).show, nexus.drawing(full, { ...device, lessMotion: true }, no).offer], [false, 'motion']);
    const d = nexus.drawing(full, { ...device, lessMotion: true }, { busy: false, motion: true });
    assert.deepEqual([d.show, d.moving], [true, false]);
  });
  test('stopped by hand it stands still and says so, but not in place of a better reason', () => {
    const d = nexus.drawing(full, device, no, true);
    assert.deepEqual([d.show, d.moving], [true, false]);
    assert.match(d.note, /you stopped it/);
    assert.match(nexus.drawing(still, device, no, true).note, /the PC is in use/);
  });
  test('where 3D cannot run there is nothing to press', () => {
    assert.deepEqual(nexus.drawing(full, { lessMotion: false, problem: 'No 3D here' }, { busy: true, motion: true }),
      { show: false, moving: false, note: 'No 3D here', offer: null });
  });
});

describe('the words', () => {
  test("a module's links both ways, with their errors", () => {
    const map = mapOf({ links: [link('core', 'oracle', 12, 1), link('oracle', 'hermes', 3)] });
    assert.deepEqual(nexus.linkWords('oracle', map), ['From Core: 12, 1 with an error', 'To Hermes: 3']);
    assert.deepEqual(nexus.linkWords('core', map), ['To Oracle: 12, 1 with an error']);
  });
  test('a link to a project, and work under way', () => {
    const map = mapOf({ projects: [project('EXS')], links: [link('core', 'project:EXS', 2, 0, { running: true }), link('oracle', 'project:EXS', 0, 0, { running: true })] });
    assert.deepEqual(nexus.linkWords('project:EXS', map), ['From Core: 2, running now', 'From Oracle: running now']);
    assert.deepEqual(nexus.linkWords('core', map), ['To The EXS: 2, running now']);
  });
  test('the headline counts what waits for you, and no trip twice', () => {
    const map = mapOf({ numbers: { waiting: 1 }, projects: [project('EXS')], links: [link('core', 'oracle'), link('oracle', 'project:EXS')] });
    assert.equal(nexus.headline(map), 'No module needs a look. 1 request waits for your OK. 1 event passed between modules in the last 24 hours.');
    assert.match(nexus.headline(mapOf({ numbers: { waiting: 2 } })), /2 requests wait for your OK/);
  });
  test('what covers the page leaves the keyboard nothing else, and gives it back', () => {
    const ownerDocument = {};
    const box = (...children) => {
      const made = { ownerDocument, children, inert: false };
      for (const child of children) child.parentElement = made;
      return made;
    };
    const [map, title, sidebar, closed, script] = [box(), box(), box(), box(), box()];
    closed.inert = true;
    const page = box(title, map);
    const main = box(page);
    ownerDocument.body = box(box(sidebar, main, closed), script);
    const all = () => [map, page, main, title, sidebar, closed, script].map(part => part.inert);
    const giveBack = nexus.onlyThis(map);
    assert.deepEqual(all(), [false, false, false, true, true, true, false]);
    giveBack();
    assert.deepEqual(all(), [false, false, false, false, false, true, false]);
  });
  test('a full screen that was left before the browser answered ends at once', async () => {
    let calls;
    // The map covers the page when it asks, and `covers` says whether it still does when the answer comes
    const ask = async (covers, answer = async () => { calls.push('enter'); }) => {
      calls = [];
      let now = true, reply;
      const asked = nexus.wholeScreen({
        documentElement: { requestFullscreen: () => new Promise(done => { reply = done; }).then(answer) },
        exitFullscreen: async () => { calls.push('leave'); },
      }, () => now);
      now = covers;
      reply();
      await asked;
      return calls;
    };
    assert.deepEqual(await ask(true), ['enter']);
    assert.deepEqual(await ask(false), ['enter', 'leave']);
    // Refused: nothing to leave, and no error
    assert.deepEqual(await ask(false, async () => { throw new TypeError('not allowed'); }), []);
    // An iPhone has no full screen to ask for
    await nexus.wholeScreen({ documentElement: {} }, () => true);
  });
  test('a reading says what there is', () => {
    assert.equal(nexus.reading(41.6, 52), '42%, 52 °C');
    assert.equal(nexus.reading(0), '0%');
    assert.equal(nexus.reading(null, 52), '52 °C');
    assert.equal(nexus.reading(null, null), 'No reading');
  });
  test('the headline names what needs a look', () => {
    assert.equal(nexus.headline(mapOf()), 'No module needs a look. Nothing passed between modules in the last 24 hours.');
    const map = mapOf({ modules: [mod('core', { state: 'trouble' }), mod('oracle')], links: [link('core', 'oracle')] });
    assert.equal(nexus.headline(map), 'Core needs a look. 1 event passed between modules in the last 24 hours.');
    map.modules[1].state = 'trouble';
    assert.match(nexus.headline(map), /^2 modules need a look: Core, Oracle\./);
  });
});

// ── Live updates ──

const tick = async () => { for (let i = 0; i < 20; i++) await null; };

function live({ hidden = false, load, answer = mapOf() } = {}) {
  const h = { hidden, sources: [], timers: new Map(), maps: [], statuses: [], errors: [], loads: 0, now: 1e12, answer, watchers: new Set() };
  let next = 1;
  h.stop = nexus.startLive({
    load: () => { h.loads++; return load ? load(h) : Promise.resolve(h.answer); },
    createSource: () => {
      const s = { onopen: null, onmessage: null, onerror: null, closed: false, close() { this.closed = true; } };
      h.sources.push(s);
      return s;
    },
    onMap: (map, trips) => h.maps.push(trips.map(t => t.seq)),
    onStatus: s => h.statuses.push(s),
    onError: e => h.errors.push(e),
    isHidden: () => h.hidden,
    onVisibility: fn => { h.watchers.add(fn); return () => h.watchers.delete(fn); },
    setTimer: (fn, ms) => { h.timers.set(next, { fn, ms }); return next++; },
    clearTimer: id => h.timers.delete(id),
    now: () => h.now,
  });
  h.fire = ms => {
    const found = [...h.timers].find(([, t]) => t.ms === ms);
    assert.ok(found, `no timer of ${ms} ms`);
    h.timers.delete(found[0]);
    found[1].fn();
  };
  h.poll = () => { h.fire(nexus.POLL_MS); h.fire(nexus.RING_MS); };
  h.waiting = ms => [...h.timers.values()].filter(t => t.ms === ms).length;
  h.event = seq => h.sources.at(-1).onmessage({ data: JSON.stringify({ id: `e${seq}`, seq, created_at: 'now' }) });
  h.show = shown => { h.hidden = !shown; for (const fn of h.watchers) fn(); };
  return h;
}

describe('startLive', () => {
  test('loads at once, and again when the stream opens', async () => {
    const h = live();
    await tick();
    assert.equal(h.loads, 1); // the map shows without the stream
    h.sources[0].onopen();
    await tick();
    assert.equal(h.loads, 2);
    assert.ok(h.statuses.includes('live'));
  });

  test('events that come together ask once, and only their trips travel', async () => {
    const h = live({ answer: mapOf({ recent: [trip(1)] }) });
    await tick();
    h.sources[0].onopen();
    await tick();
    h.answer = mapOf({ recent: [trip(3), trip(2), trip(1)] });
    h.event(2);
    h.event(3);
    assert.equal(h.waiting(nexus.RING_MS), 1);
    h.fire(nexus.RING_MS);
    await tick();
    assert.equal(h.loads, 3);
    assert.deepEqual(h.maps, [[], [], [2, 3]]);
  });

  test('asked for while it loads, it loads once more', async () => {
    const answers = [];
    const h = live({ load: () => new Promise(done => answers.push(done)) });
    h.sources[0].onopen();
    h.event(1);
    h.fire(nexus.RING_MS);
    await tick();
    assert.equal(h.loads, 1);
    answers[0](mapOf());
    await tick();
    assert.equal(h.loads, 1); // not at once: two requests are never closer than RING_MS
    h.fire(nexus.RING_MS);
    assert.equal(h.loads, 2);
    answers[1](mapOf());
    await tick();
    assert.equal(h.loads, 2);
    assert.equal(h.waiting(nexus.RING_MS), 0);
  });

  test('asked for while a load fails, it loads once more', async () => {
    const answers = [];
    const h = live({ load: () => new Promise((done, fail) => answers.push({ done, fail })) });
    h.event(1);
    h.fire(nexus.RING_MS);
    answers[0].fail(new Error('down'));
    await tick();
    h.fire(nexus.RING_MS);
    assert.equal(h.loads, 2);
    answers[1].fail(new Error('down'));
    await tick();
    assert.deepEqual([h.loads, h.maps.length, h.waiting(nexus.RING_MS)], [2, 0, 0]); // nothing new: the next poll tries again
    assert.ok(h.errors.length > 0);
  });

  test('looks again every minute, without an event', async () => {
    const h = live();
    await tick();
    h.poll();
    await tick();
    assert.equal(h.loads, 2);
    assert.equal(h.waiting(nexus.POLL_MS), 1);
  });

  test('a hidden tab runs nothing: no stream, no timer, no request', async () => {
    const h = live();
    await tick();
    h.sources[0].onopen();
    h.event(1);
    await tick();
    const loads = h.loads;
    h.show(false);
    assert.equal(h.sources[0].closed, true);
    assert.equal(h.timers.size, 0);
    assert.equal(h.statuses.at(-1), 'paused');
    await tick();
    assert.equal(h.loads, loads);
  });

  test('back on the tab, what happened meanwhile never travels late', async () => {
    const h = live();
    await tick();
    h.show(false);
    h.answer = mapOf({ recent: [trip(9), trip(8)] });
    h.show(true);
    await tick();
    assert.equal(h.sources.length, 2);
    assert.deepEqual(h.maps.at(-1), []);
  });

  test('after a long silence, as when the PC slept, what came meanwhile never travels late', async () => {
    const h = live();
    await tick();
    for (const [pause, seq, travels] of [[nexus.POLL_MS, 5, [5]], [3_600_000, 6, []], [1000, 7, [7]]]) {
      h.now += pause;
      h.answer = mapOf({ recent: [trip(seq)] });
      h.poll();
      await tick();
      assert.deepEqual(h.maps.at(-1), travels);
    }
  });

  test('an answer that comes after the tab was hidden is dropped', async () => {
    const answers = [];
    const h = live({ load: () => new Promise((done, fail) => answers.push({ done, fail })) });
    h.show(false);
    answers[0].done(mapOf());
    await tick();
    assert.deepEqual(h.maps, []);
    h.show(true);
    h.show(false);
    answers[1].fail(new Error('late'));
    await tick();
    assert.deepEqual(h.errors, []);
  });

  test('opened in a hidden tab, it starts once the tab is looked at', async () => {
    const h = live({ hidden: true });
    await tick();
    assert.deepEqual([h.loads, h.sources.length], [0, 0]);
    h.show(true);
    await tick();
    assert.deepEqual([h.loads, h.sources.length], [1, 1]);
  });

  test('a failed load is said, and the next one goes on', async () => {
    let fail = true;
    const h = live({ load: () => (fail ? Promise.reject(new Error('down')) : Promise.resolve(mapOf())) });
    await tick();
    assert.equal(h.errors.length, 1);
    fail = false;
    h.poll();
    await tick();
    assert.equal(h.maps.length, 1);
  });

  test('a load that fails when the stream opens is said too, once', async () => {
    let fail = false;
    const h = live({ load: () => (fail ? Promise.reject(new Error('down')) : Promise.resolve(mapOf())) });
    await tick();
    fail = true;
    h.sources[0].onopen();
    await tick();
    assert.equal(h.errors.length, 1);
    assert.equal(h.statuses.at(-1), 'reconnecting');
  });

  test('stopping ends everything', async () => {
    const h = live();
    await tick();
    h.stop();
    assert.equal(h.timers.size, 0);
    assert.equal(h.watchers.size, 0);
    assert.equal(h.sources[0].closed, true);
  });
});

// ── Places ──

describe('where things stand', () => {
  const projects = count => Array.from({ length: count }, (_, i) => nexus.projectSpot(i, count));
  const camera = (spots, width, height, turn = scene.START.turn) => {
    const made = new THREE.PerspectiveCamera(42, 1, 0.1, 800);
    scene.placeCamera(made, width / height, { turn, tilt: scene.START.tilt, far: scene.cameraDistance(spots, width, height), to: scene.HOME });
    return made;
  };
  for (const [width, height] of [[1100, 640], [1400, 760], [1180, 1080]]) {
    test(`from the start no module covers another at ${width} by ${height}`, () => {
      const made = camera([...Object.values(nexus.SPOTS), ...projects(4)], width, height);
      const pixels = v => {
        const p = v.clone().project(made);
        return [((p.x + 1) / 2) * width, ((1 - p.y) / 2) * height];
      };
      const shown = Object.entries(nexus.SPOTS).map(([id, spot]) => {
        const at = new THREE.Vector3(...spot);
        const [x, y] = pixels(at);
        return { id, x, y, radius: Math.abs(pixels(at.clone().setY(at.y + (id === 'core' ? scene.CORE_SIZE : 0.5)))[1] - y) };
      });
      for (const a of shown) for (const b of shown) {
        if (a !== b) assert.ok(Math.hypot(a.x - b.x, a.y - b.y) > a.radius + b.radius, `${a.id} and ${b.id}`);
      }
    });
  }
  test('turned any way, nothing leaves the picture, with any number of projects', () => {
    for (const [width, height] of [[1155, 640], [900, 760], [548, 480], [320, 280], [3840, 2160]]) {
      for (const count of [0, 1, 5, 12]) {
        const spots = [...Object.values(nexus.SPOTS), ...projects(count)];
        for (let turn = 0; turn < 6.3; turn += 0.37) {
          const made = camera(spots, width, height, turn);
          for (const spot of spots) {
            const low = new THREE.Vector3(...spot).setY(spot[1] - 0.55).project(made);
            assert.ok(Math.abs(low.x) < 1 && Math.abs(low.y) < 1, `${spot} at ${turn.toFixed(1)} in ${width} by ${height}`);
          }
        }
      }
    }
  });
  test('numbers at the sides push the map back, not aside', () => {
    const spots = Object.values(nexus.SPOTS);
    assert.ok(scene.cameraDistance(spots, 700, 1080) > scene.cameraDistance(spots, 1920, 1080));
  });
  test('a module the page does not know yet gets a place of its own', () => {
    assert.deepEqual(nexus.spotOf('core', 3), nexus.SPOTS.core);
    const spots = [nexus.spotOf('new', 13), nexus.spotOf('newer', 14), nexus.spotOf('toString', 15)];
    for (const spot of spots) assert.ok(Math.hypot(spot[0], spot[2]) > 6.2);
    assert.notDeepEqual(spots[0], spots[1]);
  });
  test('projects have a color each, and none that means something else', () => {
    assert.equal(new Set(nexus.PROJECT_COLORS).size, 12);
    for (const color of nexus.PROJECT_COLORS) {
      const { h } = new THREE.Color(color).getHSL({});
      assert.ok(h > 0.13 && h < 0.95, `${color} is too near orange or red`);
    }
    assert.equal(nexus.projectColor(13), nexus.PROJECT_COLORS[1]);
  });
  test('a line starts and ends outside what it joins, and the way back is a line of its own', () => {
    const [a, b] = [new THREE.Vector3(0, 0, 0), new THREE.Vector3(5, 1, 0)];
    const there = scene.linkCurve(a, b, 1.8, 0.6);
    assert.ok(Math.abs(there.getPoint(0).distanceTo(a) - 1.8) < 1e-9 && Math.abs(there.getPoint(1).distanceTo(b) - 0.6) < 1e-9);
    assert.ok(there.getPoint(0.5).distanceTo(scene.linkCurve(b, a, 0.6, 1.8).getPoint(0.5)) > 0.5);
  });
});

// ── Drawing on demand ──

// The scene with a renderer that only counts, in just enough of a browser
function drawn() {
  const h = { now: 1000, frames: [], renders: 0, released: 0, picked: [], lost: 0, listeners: {}, timers: new Map() };
  const element = () => ({
    style: {}, children: [], append(...c) { this.children.push(...c); }, remove() {},
    addEventListener(name, fn) { (h.listeners[name] ??= []).push(fn); },
    removeEventListener(name, fn) { h.listeners[name] = h.listeners[name].filter(f => f !== fn); },
    setPointerCapture() {}, getBoundingClientRect: () => ({ left: 0, top: 0, width: 0, height: 0 }),
  });
  class Renderer {
    domElement = { ...element(), getBoundingClientRect: () => ({ left: 0, top: 0, width: 1000, height: 560 }) };
    setPixelRatio(ratio) { h.ratio = ratio; }
    setSize() {}
    render() { h.renders++; }
    dispose() {}
    forceContextLoss() { h.released++; h.listeners.webglcontextlost?.forEach(fn => fn({ preventDefault() {} })); }
  }
  const page = {
    document: Object.assign(element(), { createElement: element, hidden: false }), window: { devicePixelRatio: 3 }, performance: { now: () => h.now },
    requestAnimationFrame: fn => h.frames.push(fn), cancelAnimationFrame: () => { h.frames = []; },
    ResizeObserver: class { constructor(fn) { h.resize = fn; } observe() {} disconnect() {} },
    IntersectionObserver: class { constructor(fn) { h.inView = yes => fn([{ isIntersecting: yes }]); } observe() {} disconnect() {} },
    setTimeout: (fn, ms) => { h.timers.set(fn, ms); return fn; }, clearTimeout: fn => h.timers.delete(fn),
  };
  h.hide = hidden => { page.document.hidden = hidden; h.listeners.visibilitychange.forEach(fn => fn()); };
  const file = readFileSync(`${root}lib/nexus-scene.ts`, 'utf8');
  const { outputText } = ts.transpileModule(file, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } });
  const compiled = { exports: {} };
  new Function('require', 'exports', ...Object.keys(page), outputText)(
    name => (name === 'three' ? { ...THREE, WebGLRenderer: Renderer } : nexus), compiled.exports, ...Object.values(page));
  h.box = { ...element(), clientWidth: 1000, clientHeight: 560 };
  h.scene = new compiled.exports.NexusScene(h.box, { select: id => h.picked.push(id), lost: () => h.lost++ });
  // Runs what was asked for, up to this many milliseconds, and says how many frames were drawn
  h.run = (ms = 200) => {
    const before = h.renders;
    for (const end = h.now + ms; h.now < end && h.frames.length;) {
      h.now += 16;
      for (const fn of h.frames.splice(0)) fn(h.now);
    }
    return h.renders - before;
  };
  return h;
}

describe('the scene', () => {
  const shop = project('EXS', { events: 30, color: 1 });
  const map = mapOf({ links: [link('core', 'oracle', 5)] });
  const withShop = (links, extra = {}) => mapOf({ projects: [shop], links, ...extra });
  const still = (shown = map) => {
    const h = drawn();
    h.scene.setMoving(false);
    h.scene.setMap(shown);
    h.run();
    return h;
  };
  const send = (h, name, x, y) => h.listeners[name].forEach(fn => fn({ type: name, pointerId: 1, button: 0, clientX: x, clientY: y }));
  const tap = (h, x, y) => ['pointerdown', 'pointerup'].forEach(name => send(h, name, x, y));
  const onScreen = (h, id) => {
    const spot = h.scene.nodes.get(id).at.clone().project(h.scene.camera);
    return [((spot.x + 1) / 2) * 1000, ((1 - spot.y) / 2) * 560];
  };

  test('standing still it draws once for a new map, and then nothing until something happens', () => {
    const h = drawn();
    h.scene.setMoving(false);
    h.scene.setMap(map);
    assert.ok(h.run() >= 1);
    assert.equal(h.frames.length, 0);
    assert.equal(h.run(60_000), 0);
  });
  test('moving, it turns slowly, at 30 frames a second at most', () => {
    const h = drawn();
    h.scene.setMap(map);
    h.run(1000);
    const before = h.scene.view.turn;
    const frames = h.run(10_000);
    assert.ok(frames > 200 && frames <= 313, `${frames} frames in 10 seconds`);
    assert.ok(Math.abs(h.scene.view.turn - before - 0.25) < 0.02);
  });
  test('after you turned it, it rests before it goes on', () => {
    const h = drawn();
    h.scene.setMap(map);
    h.run();
    send(h, 'pointerdown', 500, 280);
    send(h, 'pointermove', 560, 280);
    h.run(3000); // held: it waits for the hand
    const turned = h.scene.view.turn;
    assert.ok(turned < scene.START.turn - 0.3);
    send(h, 'pointerup', 560, 280);
    h.run(7000);
    assert.equal(h.scene.view.turn, turned);
    h.run(4000);
    assert.ok(h.scene.view.turn > turned);
    assert.deepEqual(h.picked, []);
  });
  test('tilted by hand, nothing leaves the picture either', () => {
    const projects = Array.from({ length: 12 }, (_, i) => project(`P${i}`, { color: i }));
    for (const [pull, moving] of [[-400, false], [400, false], [-400, true], [400, true]]) {
      const h = still(mapOf({ modules: Object.keys(nexus.SPOTS).map(id => mod(id)), projects }));
      Object.assign(h.box, { clientWidth: 3840, clientHeight: 2160 });
      h.resize();
      h.run();
      const before = h.scene.view.far;
      h.scene.setMoving(moving);
      h.run(40);
      send(h, 'pointerdown', 500, 280);
      send(h, 'pointermove', 500, 280 + pull);
      h.run(moving ? 40 : 200); // moving, already in the first frame
      for (const [id, node] of h.scene.nodes) {
        const at = node.at.clone().project(h.scene.camera);
        assert.ok(Math.abs(at.x) < 1 && Math.abs(at.y) < 1, `${id} pulled by ${pull}${moving ? ', moving' : ''}`);
      }
      h.scene.setMoving(false);
      h.scene.select('core');
      h.scene.select(null);
      h.run();
      assert.equal(h.scene.view.far, before);
    }
  });
  test('a line has a dot for each late event, in its project\'s color, and more while work runs', () => {
    const h = still(withShop([
      link('core', 'oracle', 9, 0, { lately: { '': 2, 'project:EXS': 1 } }),
      link('oracle', 'project:EXS', 99, 0, { lately: { 'project:EXS': 99 } }),
      link('core', 'hermes', 0, 0, { running: true }),
      link('hermes', 'core', 400),
    ]));
    const dots = id => h.scene.lines.get(id).dots;
    const green = new THREE.Color(nexus.projectColor(1)).getHexString();
    assert.deepEqual(dots('core>oracle').map(d => d.color.getHexString()), ['ffffff', 'ffffff', green]);
    assert.equal(dots('oracle>project:EXS').length, 24); // at most
    assert.equal(dots('core>hermes').length, 10);
    assert.equal(dots('hermes>core').length, 0); // all of it is over 15 minutes old
    assert.equal(h.scene.stream.geometry.getAttribute('position').count, 37 * 4);
  });
  test('on a busy line each project still has its share of dots, whatever order they came in', () => {
    const colors = lately => still(withShop([link('core', 'oracle', 55, 0, { lately })])).scene.lines.get('core>oracle').dots.map(d => d.color.getHexString());
    const mixed = colors({ '': 40, 'project:EXS': 15 });
    assert.equal(mixed.filter(c => c !== 'ffffff').length, 6);
    assert.deepEqual(colors({ 'project:EXS': 15, '': 40 }), mixed);
  });
  test('many projects on one line still keep to 24 dots, and none is left out', () => {
    const projects = Array.from({ length: 12 }, (_, i) => project(`P${i}`, { color: i }));
    const lately = Object.fromEntries([['', 500], ...projects.map(p => [p.id, 1])]);
    const { dots } = still(mapOf({ projects, links: [link('core', 'oracle', 512, 0, { lately })] })).scene.lines.get('core>oracle');
    assert.equal(dots.length, 24);
    assert.equal(new Set(dots.map(d => d.color.getHexString())).size, 13);
  });
  test('a project with few of the day\'s many events still has a speck in the ball', () => {
    const specks = day => {
      const tints = still(withShop([], { numbers: { day } })).scene.specks.geometry.getAttribute('color');
      const green = new THREE.Color(nexus.projectColor(1));
      return Array.from({ length: tints.count }, (_, i) => tints.getX(i)).filter(red => Math.abs(red - green.r) < 1e-6).length;
    };
    assert.equal(specks(90_000), 1); // 30 of them: less than one in 600
    assert.equal(specks(70), 30);
    // Nothing but projects that day, and the small ones come last
    const many = [project('BIG', { events: 89_989, color: 0 }), ...Array.from({ length: 11 }, (_, i) => project(`P${i}`, { events: 1, color: i + 1 }))];
    const tints = still(mapOf({ projects: many, numbers: { day: 90_000 } })).scene.specks.geometry.getAttribute('color');
    assert.equal(tints.count, 600);
    assert.equal(new Set(Array.from({ length: 600 }, (_, i) => `${tints.getX(i)} ${tints.getY(i)} ${tints.getZ(i)}`)).size, 12);
  });
  test('a dot keeps its place when another comes', () => {
    const offsets = count => still(mapOf({ links: [link('core', 'oracle', 9, 0, { lately: { '': count } })] })).scene.lines.get('core>oracle').dots.map(d => d.offset);
    assert.deepEqual(offsets(3).slice(0, 2), offsets(2));
  });
  test('the dots go along their line, and stay where they are when it stands still', () => {
    const h = drawn();
    h.scene.setMap(mapOf({ links: [link('core', 'oracle', 1, 0, { lately: { '': 1 } })] }));
    h.run();
    const place = () => [0, 1, 2].map(i => h.scene.stream.geometry.getAttribute('position').array[i]);
    const before = place();
    h.run(500);
    assert.notDeepEqual(place(), before);
    h.scene.setMoving(false);
    h.run();
    const stood = place();
    h.scene.setMap(mapOf({ links: [link('core', 'oracle', 2, 0, { lately: { '': 1 } })] }));
    h.run();
    assert.deepEqual(place(), stood);
  });
  test('the ball holds the day\'s events, 600 at most, the project\'s in its color', () => {
    const count = day => still(withShop([], { numbers: { day } })).scene.specks.geometry.getAttribute('position').count;
    assert.deepEqual([count(0), count(40), count(9000)], [0, 40, 600]);
    const h = still(withShop([], { numbers: { day: 40 } }));
    const tints = h.scene.specks.geometry.getAttribute('color');
    const green = new THREE.Color(nexus.projectColor(1));
    const its = Array.from({ length: 40 }, (_, i) => Math.abs(tints.getX(i) - green.r) < 1e-6).filter(Boolean);
    assert.equal(its.length, 30);
  });
  test('a trip goes on from the module to its project, and then is gone', () => {
    const h = drawn();
    h.scene.setMap(withShop([link('core', 'oracle'), link('oracle', 'project:EXS')]));
    h.run();
    h.scene.travel([trip(1, 'core', { project: 'project:EXS' })]);
    const [made] = h.scene.trips;
    assert.equal(made.legs.length, 2);
    h.run(700);
    const near = id => made.ball.position.distanceTo(h.scene.nodes.get(id).at);
    assert.ok(made.ball.visible);
    h.run(700);
    assert.ok(near('oracle') < 1.2);
    h.run(1500);
    assert.ok(near('project:EXS') < 1.4);
    assert.ok(h.scene.nodes.get('oracle').flashAt > 0); // it flared up on the way
    h.run(400);
    assert.equal(h.scene.trips.length, 0);
    assert.ok(h.scene.nodes.get('project:EXS').flashAt > h.scene.nodes.get('oracle').flashAt);
  });
  test('a trip on a line that is not there is left out', () => {
    const h = drawn();
    h.scene.setMap(map);
    h.scene.travel([trip(1, 'hermes'), trip(2, null)]);
    assert.equal(h.scene.trips.length, 0);
  });
  test('what waits for your OK has an orange ring and says so; nothing else does', () => {
    const h = still(mapOf({ projects: [project('EXS', { waiting: 2, state: 'waiting' }), project('DEM')] }));
    const [exs, dem] = ['project:EXS', 'project:DEM'].map(id => h.scene.nodes.get(id));
    assert.deepEqual([exs.halo.visible, dem.halo.visible, h.scene.nodes.get('core').halo.visible], [true, false, false]);
    assert.deepEqual([exs.waitLine.textContent, dem.waitLine.textContent], ['2 wait for your OK', '']);
  });
  test('a module in trouble is red', () => {
    const h = still(mapOf({ modules: [mod('core'), mod('oracle', { state: 'trouble' })] }));
    assert.equal(h.scene.nodes.get('oracle').glow.material.color.getHexString(), 'ef4444');
  });
  test('picked, it flies there from outside; let go, it flies back', () => {
    const h = drawn();
    h.scene.setMap(map);
    h.run();
    const far = h.scene.view.far;
    h.scene.select('oracle');
    h.run(300);
    assert.ok(h.scene.view.far < far && h.scene.view.far > 7.5); // on its way
    h.run(5000);
    const { view, camera, nodes } = h.scene;
    assert.ok(Math.abs(view.far - 7.5) < 0.01 && view.to.distanceTo(nodes.get('oracle').at) < 0.02);
    assert.ok(camera.position.distanceTo(nodes.get('oracle').at) < camera.position.distanceTo(nodes.get('core').at));
    const turned = view.turn;
    h.run(3000);
    assert.ok(Math.abs(view.turn - turned) < 0.01); // it holds still to be read
    h.scene.select(null);
    h.run(6000);
    assert.ok(Math.abs(view.far - far) < 0.01);
  });
  test('where nothing may move it is there at once, in one frame', () => {
    const h = still();
    h.scene.select('oracle');
    assert.equal(h.run(5000), 1);
    assert.equal(h.scene.view.far, 7.5);
  });
  test('picked in a narrow picture, all of it fits', () => {
    const h = still();
    Object.assign(h.box, { clientWidth: 360, clientHeight: 780 });
    h.resize();
    h.scene.select('core');
    h.run();
    const { camera } = h.scene;
    const edge = new THREE.Vector3().setFromMatrixColumn(camera.matrixWorld, 0).multiplyScalar(scene.CORE_SIZE).project(camera);
    assert.ok(Math.abs(edge.x) < 0.9, `${edge.x}`);
    Object.assign(h.box, { clientWidth: 1000, clientHeight: 560 }); // turned on its side
    h.resize();
    h.run();
    assert.equal(h.scene.view.far, 9);
  });
  test('a picked project that finds another place is followed there', () => {
    const h = still(withShop([]));
    h.scene.select('project:EXS');
    h.run();
    h.scene.setMap(mapOf({ projects: [project('NEW'), shop, project('ONE')] }));
    h.run();
    assert.ok(h.scene.view.to.equals(h.scene.nodes.get('project:EXS').at));
  });
  test('a picked project that is gone is let go, and the page hears of it', () => {
    const h = still(withShop([]));
    h.scene.select('project:EXS');
    h.run();
    h.scene.setMap(map);
    assert.deepEqual(h.picked, [null]);
    h.scene.select(null); // what the page answers
    h.run();
    assert.equal(h.scene.view.far, h.scene.wholeFar());
    assert.equal(h.scene.nodes.get('core').dim, 1);
  });
  test('told to stand still, a line lights up and dims again: a frame each', () => {
    const h = still();
    h.scene.travel([trip(1)]);
    assert.equal(h.run(3000), 1);
    const [[dim, ms]] = h.timers;
    h.now += ms;
    dim();
    assert.equal(h.run(), 1);
    assert.equal(h.frames.length, 0);
  });
  test('a lit line stays red when a good event follows a bad one', () => {
    const h = still();
    h.scene.travel([trip(1, 'core', { ok: false }), trip(2)]);
    const [line] = h.scene.lines.values();
    assert.equal(line.bad, true);
    h.now += 6000;
    h.scene.travel([trip(3)]);
    assert.equal(line.bad, false);
  });
  test('each lit line goes out at its own time', () => {
    const h = still(mapOf({ links: [link('core', 'oracle'), link('core', 'hermes')] }));
    const opacity = id => h.scene.lines.get(id).tube.material.opacity;
    const dim = () => {
      const [[fn, ms]] = h.timers;
      h.timers.clear();
      h.now += ms;
      fn();
    };
    h.scene.travel([trip(1)]);
    h.now += 4000;
    h.scene.travel([trip(2, 'core', { receiver: 'hermes' })]);
    dim();
    assert.deepEqual([opacity('core>oracle') < 1, opacity('core>hermes')], [true, 1]);
    dim();
    assert.ok(opacity('core>hermes') < 1);
    assert.equal(h.timers.size, 0);
  });
  test('a hidden tab drops what was on its way and what was lit', () => {
    const h = drawn();
    h.scene.setMap(map);
    h.run();
    h.scene.travel([trip(1), trip(2)]);
    h.run(200);
    h.hide(true);
    h.hide(false);
    assert.equal(h.scene.trips.length, 0);
    h.scene.setMoving(false);
    h.scene.travel([trip(3)]);
    h.hide(true);
    assert.equal(h.timers.size, 0);
    assert.ok(h.scene.lines.get('core>oracle').tube.material.opacity < 1);
  });
  test('scrolled away it draws nothing', () => {
    const h = drawn();
    h.scene.setMap(map);
    h.run();
    h.scene.travel([trip(1)]);
    h.inView(false);
    h.run();
    h.scene.travel([trip(2)]);
    h.scene.setMap(map);
    assert.equal(h.run(5000), 0);
    h.inView(true);
    assert.ok(h.run(1000) > 20);
  });
  test('a tap picks what is under it, and nothing picks nothing', () => {
    const h = still(withShop([]));
    for (const id of ['core', 'oracle', 'project:EXS']) tap(h, ...onScreen(h, id));
    tap(h, 5, 5);
    assert.deepEqual(h.picked, ['core', 'oracle', 'project:EXS', null]);
  });
  test('a tap on a name picks what it names; where two cross, the one that steps back is not hit', () => {
    const h = drawn();
    h.scene.setMoving(false);
    h.scene.setMap(map);
    for (const { label } of h.scene.nodes.values()) Object.assign(label, { offsetWidth: 90, offsetHeight: 30 });
    h.run();
    const { box } = h.scene.nodes.get('oracle');
    assert.ok(box.shown);
    tap(h, box.x + 4, box.y + 26);
    assert.deepEqual(h.picked, ['oracle']);
    for (const { label } of h.scene.nodes.values()) Object.assign(label, { offsetWidth: 900, offsetHeight: 300 });
    h.resize();
    h.run();
    const shown = [...h.scene.nodes.values()].filter(n => n.box.shown);
    assert.ok(shown.length > 0 && shown.length < 3 && shown.every(n => n.label.style.opacity === '1'));
  });
  test('numbers at the sides push the camera back', () => {
    const h = still();
    const far = h.scene.view.far;
    h.scene.setAside(300);
    h.run();
    assert.ok(h.scene.view.far > far);
  });
  test('a big screen is drawn with no more pixels than 2560 by 1440', () => {
    const h = still();
    Object.assign(h.box, { clientWidth: 3840, clientHeight: 2160 });
    h.resize();
    assert.ok(Math.abs(3840 * 2160 * h.ratio ** 2 - 2560 * 1440) < 1);
  });
  test('a module, project or line that is gone leaves the map', () => {
    const h = drawn();
    h.scene.setMap(withShop([link('core', 'oracle'), link('oracle', 'project:EXS')]));
    h.scene.travel([trip(1, 'core', { project: 'project:EXS' })]);
    h.scene.setMap(mapOf({ modules: [mod('core')] }));
    assert.deepEqual([h.scene.nodes.size, h.scene.lines.size, h.scene.trips.length], [1, 0, 0]);
    h.run();
  });
  test('taken off the page it gives the card back, and does not call that a loss', () => {
    const h = drawn();
    h.scene.setMap(map);
    h.scene.travel([trip(1)]);
    h.scene.dispose();
    assert.deepEqual([h.released, h.lost, h.run(5000)], [1, 0, 0]);
    assert.ok(Object.values(h.listeners).every(list => list.length === 0));
  });
  test('the browser taking the card back is said', () => {
    const h = drawn();
    h.listeners.webglcontextlost.forEach(fn => fn({ preventDefault() {} }));
    assert.equal(h.lost, 1);
  });
});

test('no other page carries the 3D library', () => {
  const files = ['app', 'components', 'lib'].flatMap(folder =>
    readdirSync(root + folder, { recursive: true }).filter(f => /\.tsx?$/.test(f)).map(f => `${folder}/${f}`));
  const using = files.filter(f => /from 'three|import\('three|^import (?!type).*nexus-scene/m.test(readFileSync(root + f, 'utf8')));
  assert.deepEqual(using, ['lib/nexus-scene.ts']);
});
