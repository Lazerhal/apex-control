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

const mod = (id, extra = {}) => ({ id, name: id[0].toUpperCase() + id.slice(1), about: '', state: 'fine', words: '', events: 0, last_at: null, ...extra });
const link = (sender, receiver, count = 1, errors = 0) => ({ sender, receiver, count, errors, last_at: '2027-01-01T00:00:00Z', last_what: 'x' });
const trip = (seq, sender = 'core', extra = {}) => ({ seq, at: '2027-01-01T00:00:00Z', sender, receiver: 'oracle', what: 'job completed', ok: true, ...extra });
const mapOf = (extra = {}) => ({ hours: 24, seq: 0, pace: { level: 'full', why: '' }, modules: [mod('core'), mod('oracle'), mod('hermes')], links: [], recent: [], ...extra });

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

describe('where the modules stand', () => {
  // The space a name takes under its module, in pixels: with its state under it, or on a phone alone
  for (const [width, height, half, tall] of [[1000, 560, 42, 31], [1400, 640, 42, 31], [720, 500, 42, 31], [360, 420, 28, 16]]) {
    test(`from the start nothing covers a module or its name at ${width} by ${height}`, () => {
      const camera = new THREE.PerspectiveCamera(42, 1, 0.1, 100);
      scene.placeCamera(camera, width / height, scene.START.turn, scene.START.tilt);
      const pixels = v => {
        const p = v.clone().project(camera);
        return [((p.x + 1) / 2) * width, ((1 - p.y) / 2) * height];
      };
      const shown = Object.entries(nexus.SPOTS).map(([id, spot]) => {
        const at = new THREE.Vector3(...spot);
        const size = id === 'core' ? 0.95 : 0.62; // with some hundred events
        const [x, y] = pixels(at);
        const radius = Math.abs(pixels(at.clone().setY(at.y + size))[1] - y);
        const [nameX, nameY] = pixels(at.clone().setY(at.y - size - 0.12));
        return { id, ball: [x - radius, y - radius, x + radius, y + radius], name: [nameX - half, nameY, nameX + half, nameY + tall] };
      });
      const cross = (a, b) => a[0] < b[2] && b[0] < a[2] && a[1] < b[3] && b[1] < a[3];
      for (const a of shown) {
        assert.ok(a.name[0] > 0 && a.name[2] < width && a.ball[1] > 0 && a.name[3] < height, `${a.id} is cut off`);
        for (const b of shown) {
          if (a === b) continue;
          assert.ok(!cross(a.name, b.name), `${a.id} and ${b.id}: names`);
          assert.ok(!cross(a.name, b.ball), `${b.id} covers the name of ${a.id}`);
        }
      }
    });
  }
  test('turned and tilted any way, no module leaves the picture', () => {
    for (const [width, height] of [[1155, 570], [900, 600], [548, 480], [320, 280]]) {
      for (let turn = 0; turn < 6.3; turn += 0.1) {
        for (const tilt of [scene.START.tilt, ...Array.from({ length: 11 }, (_, i) => scene.TILT.min + i * (scene.TILT.max - scene.TILT.min) / 10)]) {
          const camera = new THREE.PerspectiveCamera(42, 1, 0.1, 400);
          scene.placeCamera(camera, width / height, turn, tilt);
          for (const [id, spot] of Object.entries(nexus.SPOTS)) {
            const low = new THREE.Vector3(...spot).setY(spot[1] - 0.62).project(camera);
            assert.ok(Math.abs(low.x) < 0.97 && Math.abs(low.y) < 0.97, `${id} at ${turn.toFixed(1)}, ${tilt.toFixed(2)} in ${width} by ${height}`);
          }
        }
      }
    }
  });
  test('a module the page does not know yet gets a place of its own', () => {
    assert.deepEqual(nexus.spotOf('core', 3), nexus.SPOTS.core);
    const spots = [nexus.spotOf('new', 13), nexus.spotOf('newer', 14), nexus.spotOf('toString', 15)];
    for (const spot of spots) assert.ok(Math.hypot(spot[0], spot[2]) > 7.9);
    assert.notDeepEqual(spots[0], spots[1]);
  });
  test('the way there and the way back are two lines', () => {
    const [a, b] = [new THREE.Vector3(...nexus.SPOTS.core), new THREE.Vector3(...nexus.SPOTS.oracle)];
    const there = scene.linkCurve(a, b).getPoint(0.5);
    const back = scene.linkCurve(b, a).getPoint(0.5);
    assert.ok(there.distanceTo(back) > 0.5);
    assert.ok(scene.linkCurve(a, b).getPoint(1).distanceTo(b) < 1e-9);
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
    setPixelRatio() {}
    setSize() {}
    render() { h.renders++; }
    dispose() {}
    forceContextLoss() { h.released++; h.listeners.webglcontextlost?.forEach(fn => fn({ preventDefault() {} })); }
  }
  const page = {
    document: Object.assign(element(), { createElement: element, hidden: false }), window: { devicePixelRatio: 3 }, performance: { now: () => h.now },
    requestAnimationFrame: fn => h.frames.push(fn), cancelAnimationFrame: () => { h.frames = []; },
    ResizeObserver: class { observe() {} disconnect() {} },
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
  const map = mapOf({ links: [link('core', 'oracle', 5)] });
  test('draws once for a new map, and then nothing until something happens', () => {
    const h = drawn();
    h.scene.setMap(map);
    assert.ok(h.run() >= 1);
    assert.equal(h.frames.length, 0);
    assert.equal(h.run(60_000), 0);
  });
  test('a trip is drawn at 30 frames a second at most, and then it is still again', () => {
    const h = drawn();
    h.scene.setMap(map);
    h.run();
    h.scene.travel([trip(1)]);
    const frames = h.run(5000);
    assert.ok(frames > 20 && frames <= 55, `${frames} frames for 1.6 seconds`);
    assert.equal(h.frames.length, 0);
  });
  test('a trip on a line that is not there is left out', () => {
    const h = drawn();
    h.scene.setMap(map);
    h.run();
    h.scene.travel([trip(1, 'hermes'), trip(2, null)]);
    assert.ok(h.run(5000) <= 1);
  });
  test('told to stand still, a line lights up and dims again: a frame each', () => {
    const h = drawn();
    h.scene.setMap(map);
    h.scene.setMoving(false);
    h.run();
    h.scene.travel([trip(1)]);
    assert.equal(h.run(3000), 1);
    const [[dim, ms]] = h.timers;
    h.now += ms;
    dim();
    assert.equal(h.run(), 1);
    assert.equal(h.frames.length, 0);
  });
  test('a lit line stays red when a good event follows a bad one', () => {
    const h = drawn();
    h.scene.setMap(map);
    h.scene.setMoving(false);
    h.scene.travel([trip(1, 'core', { ok: false }), trip(2)]);
    const [line] = h.scene.lines.values();
    assert.equal(line.bad, true);
    h.now += 6000;
    h.scene.travel([trip(3)]);
    assert.equal(line.bad, false);
  });
  test('each lit line goes out at its own time', () => {
    const h = drawn();
    h.scene.setMap(mapOf({ links: [link('core', 'oracle'), link('core', 'hermes')] }));
    h.scene.setMoving(false);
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
    assert.ok(h.run(5000) <= 1);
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
    assert.equal(h.run(5000), 1);
  });
  test('a tap picks the module under it, a drag only turns the map', () => {
    const h = drawn();
    h.scene.setMap(map);
    h.run();
    const send = (name, x, y) => h.listeners[name].forEach(fn => fn({ type: name, pointerId: 1, button: 0, clientX: x, clientY: y }));
    send('pointerdown', 500, 280);
    send('pointerup', 500, 280);
    assert.deepEqual(h.picked, ['core']);
    send('pointerdown', 500, 280);
    send('pointermove', 560, 280);
    send('pointerup', 560, 280);
    assert.deepEqual(h.picked, ['core']);
    assert.equal(h.run(), 1);
    send('pointerdown', 5, 5);
    send('pointerup', 5, 5);
    assert.deepEqual(h.picked, ['core', null]);
  });
  test('a tap on a name picks its module, and the one on top where two names cross', () => {
    const h = drawn();
    h.scene.setMap(map);
    h.run();
    const tap = (x, y) => ['pointerdown', 'pointerup'].forEach(name =>
      h.listeners[name].forEach(fn => fn({ type: name, pointerId: 1, button: 0, clientX: x, clientY: y })));
    const name = (id, left, zIndex) => {
      const { label } = h.scene.nodes.get(id);
      label.getBoundingClientRect = () => ({ left, top: 530, width: 60, height: 28 });
      label.style.zIndex = zIndex;
    };
    name('oracle', 10, '50');
    name('hermes', 50, '900');
    tap(20, 540);
    tap(60, 540);
    tap(200, 540);
    assert.deepEqual(h.picked, ['oracle', 'hermes', null]);
  });
  test('an arrow stays outside a module that grows', () => {
    const h = drawn();
    h.scene.setMap(map);
    const [line] = h.scene.lines.values();
    const far = () => line.head.position.distanceTo(new THREE.Vector3(...nexus.SPOTS.oracle));
    const before = far();
    h.scene.setMap({ ...map, modules: map.modules.map(m => ({ ...m, events: 900 })) });
    assert.ok(far() > before + 0.1);
  });
  test('a module or line that is gone leaves the map', () => {
    const h = drawn();
    h.scene.setMap(map);
    h.scene.travel([trip(1)]);
    h.scene.setMap(mapOf({ modules: [mod('core')] }));
    assert.ok(h.run(5000) <= 1);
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
