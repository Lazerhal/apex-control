// Draws the Nexus map with three.js. Loaded only when the map is shown (components/nexus-view.tsx), so
// no other page carries the library.
//
// Everything that glows is a soft round picture laid on top of what is behind it, made here once: no
// shader and no pass over the finished frame, so it stays light on the card. While things may move the
// map turns slowly and is drawn FRAME_MS apart. Standing still it is drawn only when something changed.
//
// What the dots are (src/nexus.py): on a line, its events of the last 15 minutes, going round and round;
// in the glass ball, the events of the last day; a bright one, an event that came in just now.
import {
  AdditiveBlending, BufferAttribute, BufferGeometry, Color, ConeGeometry, DataTexture, LinearFilter,
  LinearMipmapLinearFilter, LineBasicMaterial, LineLoop, Mesh, MeshBasicMaterial, PerspectiveCamera, Points,
  PointsMaterial, QuadraticBezierCurve3, Scene, Sprite, SpriteMaterial, TubeGeometry, Vector3, WebGLRenderer,
} from 'three';
import { projectColor, projectSpot, STATES, spotOf, WAITING_COLOR, type NexusLink, type NexusMap, type NexusTrip, type Spot } from './nexus';

const FRAME_MS = 1000 / 30; // enough for a dot to glide, at half the work of 60
const MAX_PIXELS = 2560 * 1440; // a bigger screen gets a slightly softer map instead of a busier card
const TRIP_MS = 1500; // one line
const GAP_MS = 180; // between trips that came together
const MAX_TRIPS = 30;
const LIT_MS = 5000; // how long a line stays lit when nothing may travel
const MAX_DOTS = 24; // on one line
const RUNNING_DOTS = 10; // more of them, and twice as fast, while work runs there
const LAP = 9; // seconds a dot takes along its line
const TAIL = 4; // pictures a dot is drawn with, each fainter than the one before it
const MAX_SPECKS = 600; // in the ball
const DRIFT = 0.025; // radians a second: once round in four minutes
const REST_MS = 8000; // after you turned it yourself

const BACK = new Color('#05080F');
const ICE = new Color('#8FC2FF');
const LINK = new Color('#5E84B8');
const WHITE = new Color('#FFFFFF');
const BAD = new Color('#EF4444');
const WAITS = new Color(WAITING_COLOR);

// Where the camera starts, and how far it may be tilted
export const START = { turn: 0.1, tilt: 0.37 };
const TILT = { min: -0.2, max: 1.1 };
const FOV = 42;
const HALF = Math.tan((FOV * Math.PI) / 360);
const NARROW = 480; // pixels: below this, only names fit beside each other
const TINY = 280; // below this not even names fit: they are in the list
// What the camera looks at while nothing is picked: a little under Core, as the front of the map hangs lower
export const HOME = new Vector3(0, -0.7, 0);
export const CORE_SIZE = 1.75;
// How near the camera comes to what you picked
const NEAR = { core: 9, module: 7.5, project: 7.5 };
// Where lines end, so that they don't run into what they join
const GAP = { core: CORE_SIZE + 0.05, module: 0.62, project: 0.72 };

type Kind = 'core' | 'module' | 'project';
type Thing = { id: string; kind: Kind; name: string; at: Vector3; size: number; color: Color; bright: number; working: boolean; waiting: number; word: string; dot: string };
type Node = Thing & {
  glass: Sprite; glow: Sprite; heart: Sprite; halo: Sprite; orbit: LineLoop<BufferGeometry, LineBasicMaterial> | null;
  label: HTMLDivElement; nameLine: HTMLDivElement; stateLine: HTMLDivElement; dotMark: HTMLSpanElement; wordMark: HTMLSpanElement; waitLine: HTMLDivElement;
  box: { x: number; y: number; w: number; h: number; shown: boolean }; measured: boolean; flashAt: number; dim: number;
};
type Dot = { offset: number; side: number; up: number; color: Color };
type Line = {
  link: NexusLink; curve: QuadraticBezierCurve3; side: Vector3; color: Color; tube: Mesh<TubeGeometry, MeshBasicMaterial>; head: Mesh<ConeGeometry, MeshBasicMaterial>;
  dots: Dot[]; litUntil: number; bad: boolean; dim: number;
};
type Trip = { ball: Sprite; tail: Sprite; legs: Line[]; startsAt: number };

const key = (sender: string, receiver: string) => `${sender}>${receiver}`;
// The same number between 0 and 1 for the same n every time, so that nothing jumps when the map is set again
const scatter = (n: number) => {
  const s = Math.sin(n * 127.1 + 11.7) * 43758.5453;
  return s - Math.floor(s);
};

// ── Places ──

// How far back the camera stands so that everything stays in the picture however the map is turned, with
// room for the names. width: what the numbers at the sides leave free
export function cameraDistance(spots: readonly Spot[], width: number, height: number, tilt = START.tilt): number {
  const wide = Math.max(0.2, width / 2 - Math.min(52, width * 0.12)) / (height / 2);
  const above = 1 - Math.min(0.12, 30 / height);
  const below = 1 - Math.min(0.3, 62 / height);
  const fits = (far: number) => spots.every(([x, fromZero, z]) => {
    const y = fromZero - HOME.y;
    for (let a = 0; a < Math.PI * 2; a += Math.PI / 12) {
      const near = x * Math.sin(a) + z * Math.cos(a);
      const depth = (far - near * Math.cos(tilt) - y * Math.sin(tilt)) * HALF;
      const up = y * Math.cos(tilt) - near * Math.sin(tilt);
      if (depth <= 0.5 || Math.abs(x * Math.cos(a) - z * Math.sin(a)) > depth * wide || up + 0.6 > depth * above || up - 0.6 < -depth * below) return false;
    }
    return true;
  });
  let [low, high] = [CORE_SIZE * 4, 400];
  for (let i = 0; i < 24; i++) {
    const middle = (low + high) / 2;
    if (fits(middle)) high = middle;
    else low = middle;
  }
  return high;
}

export function placeCamera(camera: PerspectiveCamera, aspect: number, view: { turn: number; tilt: number; far: number; to: Vector3 }): void {
  const { turn, tilt, far, to } = view;
  camera.fov = FOV;
  camera.aspect = aspect;
  camera.position.set(to.x + Math.sin(turn) * Math.cos(tilt) * far, to.y + Math.sin(tilt) * far, to.z + Math.cos(turn) * Math.cos(tilt) * far);
  camera.lookAt(to);
  camera.updateProjectionMatrix();
  camera.updateMatrixWorld();
}

// Bowed upward and a little to the sender's right, so that the way back is a line of its own
export function linkCurve(from: Vector3, to: Vector3, leave = 0, arrive = 0): QuadraticBezierCurve3 {
  const way = to.clone().sub(from);
  const a = from.clone().addScaledVector(way, leave / way.length());
  const b = to.clone().addScaledVector(way, -arrive / way.length());
  const side = new Vector3(-way.z, 0, way.x).normalize().multiplyScalar(0.12 * way.length());
  const middle = a.clone().add(b).multiplyScalar(0.5).add(side);
  middle.y += 0.1 * way.length();
  return new QuadraticBezierCurve3(a, middle, b);
}

// ── Soft pictures ──

// A white round picture whose strength at r (0 in the middle, 1 at the edge) is strength(r)
function round(strength: (r: number) => number): DataTexture {
  const size = 128;
  const data = new Uint8Array(size * size * 4);
  for (let i = 0; i < size * size; i++) {
    const r = Math.hypot((i % size) + 0.5 - size / 2, Math.floor(i / size) + 0.5 - size / 2) / (size / 2);
    data.set([255, 255, 255, r >= 1 ? 0 : Math.round(255 * Math.min(1, Math.max(0, strength(r))))], i * 4);
  }
  const picture = new DataTexture(data, size, size);
  picture.magFilter = LinearFilter;
  picture.minFilter = LinearMipmapLinearFilter;
  picture.generateMipmaps = true;
  picture.needsUpdate = true;
  return picture;
}
const RIM = 0.8; // where a ball's edge is in its picture: the rest is the light around it
export const STRENGTH = {
  glow: (r: number) => (1 - r) ** 2.4,
  dot: (r: number) => (r < 0.22 ? 1 : ((1 - r) / 0.78) ** 2.2),
  // Glass is clear in the middle and bright at its edge
  glass: (r: number) => (r < RIM ? 0.05 + 0.8 * (r / RIM) ** 8 : 0.85 * Math.exp(-(r - RIM) * 24) * (1 - r) / (1 - RIM)),
  ring: (r: number) => Math.exp(-(((r - RIM) / 0.035) ** 2)) + 0.25 * Math.exp(-(((r - RIM) / 0.11) ** 2)),
};

export class NexusScene {
  private renderer: WebGLRenderer;
  private scene = new Scene();
  private camera = new PerspectiveCamera(FOV, 1, 0.1, 800);
  private pictures = { glow: round(STRENGTH.glow), dot: round(STRENGTH.dot), glass: round(STRENGTH.glass), ring: round(STRENGTH.ring) };
  private headShape = new ConeGeometry(0.09, 0.28, 8);
  private circle = new BufferGeometry().setFromPoints(Array.from({ length: 96 }, (_, i) => new Vector3(Math.cos((i / 48) * Math.PI), 0, Math.sin((i / 48) * Math.PI))));
  private rings: LineLoop<BufferGeometry, LineBasicMaterial>[] = [];
  private nodes = new Map<string, Node>();
  private lines = new Map<string, Line>();
  private trips: Trip[] = [];
  private stream: Points<BufferGeometry, PointsMaterial>;
  private specks: Points<BufferGeometry, PointsMaterial>;
  private labels: HTMLDivElement;
  private moving = true;
  private selected: string | null = null;
  private aside = 0;
  // Where the camera is, and where it is going
  private view = { turn: START.turn, tilt: START.tilt, far: 0, to: HOME.clone() };
  private goal = { turn: null as number | null, tilt: null as number | null, far: 0, to: HOME.clone() };
  private clock = 0; // seconds that things have moved
  private turnedAt = -Infinity;
  private held = false; // a finger is on it
  private frame: number | null = null;
  private drawnAt = 0;
  private dimTimer: ReturnType<typeof setTimeout> | null = null;
  private inView = true;
  private gone = false;
  private cleanups: (() => void)[] = [];

  constructor(private box: HTMLElement, private on: { select: (id: string | null) => void; lost: () => void }) {
    // A device that would draw this on its processor gets the list instead: that is slower for everything
    // else on it. Throws where there is no WebGL at all
    this.renderer = new WebGLRenderer({ antialias: true, powerPreference: 'low-power', failIfMajorPerformanceCaveat: true });
    this.scene.background = BACK;
    const canvas = this.renderer.domElement;
    Object.assign(canvas.style, { position: 'absolute', inset: '0', width: '100%', height: '100%', display: 'block', cursor: 'grab', touchAction: 'pan-y' });
    this.labels = document.createElement('div');
    Object.assign(this.labels.style, { position: 'absolute', inset: '0', overflow: 'hidden', pointerEvents: 'none' });
    box.append(canvas, this.labels);

    for (const [height, radius] of [[4.4, 4.4], [0, 5.4], [-4.3, 4.4]]) this.addRing(height, radius, 0.3);
    this.stream = this.points(0.62, 1);
    this.specks = this.points(0.3, 0.9);

    this.listen(canvas, 'webglcontextlost', e => {
      e.preventDefault();
      if (!this.gone) this.on.lost();
    });
    this.listenToTurning(canvas);
    // A hidden tab: what was on its way or lit would otherwise go on when it is looked at again
    this.listen(document, 'visibilitychange', () => {
      if (document.hidden) this.calm();
      else this.ask();
    });
    const sizes = new ResizeObserver(() => this.resize());
    sizes.observe(box);
    const views = new IntersectionObserver(entries => {
      this.inView = entries[entries.length - 1].isIntersecting;
      if (this.inView) this.ask();
      else this.calm(); // scrolled away: what would have travelled is in the counts
    });
    views.observe(box);
    this.cleanups.push(() => sizes.disconnect(), () => views.disconnect());
    this.resize();
  }

  // ── What the page tells it ──

  setMap(map: NexusMap): void {
    const things = [
      ...map.modules.map((m, i): Thing => ({
        id: m.id, kind: m.id === 'core' ? 'core' : 'module', name: m.name, at: new Vector3(...spotOf(m.id, i)),
        // Bigger with more events, and never so big that it hides what is behind it
        size: m.id === 'core' ? CORE_SIZE : 0.34 + Math.min(0.2, Math.log10(1 + m.events) * 0.07),
        // A module's own color is the glass's: a color means a project, orange your OK, red trouble
        color: m.state === 'trouble' ? BAD : ICE,
        bright: { trouble: 1, working: 1, fine: 0.75, paused: 0.45, quiet: 0.35 }[m.state] ?? 0.5,
        working: m.state === 'working', waiting: m.waiting,
        word: (STATES[m.state] ?? STATES.quiet).label, dot: (STATES[m.state] ?? STATES.quiet).color,
      })),
      ...map.projects.map((p, i): Thing => ({
        id: p.id, kind: 'project', name: p.name, at: new Vector3(...projectSpot(i, map.projects.length)),
        size: 0.36 + Math.min(0.24, Math.log10(1 + p.events) * 0.08), color: new Color(projectColor(p.color)),
        bright: { waiting: 1, working: 1, fine: 0.85, quiet: 0.5 }[p.state] ?? 0.5,
        working: p.state === 'working', waiting: p.waiting,
        word: p.state === 'working' ? 'Work under way' : p.state === 'quiet' ? 'Quiet' : `${p.events} ${p.events === 1 ? 'event' : 'events'} in 24 h`,
        dot: projectColor(p.color),
      })),
    ];
    const target = this.selected ? this.nodes.get(this.selected)?.at.clone() : undefined;
    for (const thing of things) this.setNode(thing);
    for (const [id, node] of this.nodes) if (!things.some(t => t.id === id)) this.removeNode(id, node);
    const wanted = new Set(map.links.map(l => key(l.sender, l.receiver)));
    for (const [id, line] of this.lines) if (!wanted.has(id)) this.removeLine(id, line);
    for (const link of map.links) this.setLine(link, map);
    this.setSpecks(map);
    this.fit();
    // A picked project that is gone, or that found another place because one came or went
    const now = this.selected ? this.nodes.get(this.selected)?.at : undefined;
    if (target && !now) this.on.select(null);
    else if (target && now && !now.equals(target)) this.aim();
    this.paint();
    this.ask();
  }

  setMoving(moving: boolean): void {
    if (this.moving === moving) return;
    this.moving = moving;
    if (!moving) this.dropTrips();
    this.ask();
  }

  // What the numbers at each side cover, in pixels: the map keeps clear of it
  setAside(pixels: number): void {
    if (this.aside === pixels) return;
    this.aside = pixels;
    this.fit();
    this.ask();
  }

  // Flies to it, or back out with null
  select(id: string | null): void {
    if (this.selected === id) return;
    this.selected = id;
    this.aim();
    this.paint();
    this.ask();
  }

  travel(trips: NexusTrip[]): void {
    if (!this.inView) return;
    const now = performance.now();
    let delay = 0;
    for (const trip of trips) {
      // To the module it belongs to, and from there to its project
      const legs = [trip.sender && key(trip.sender, trip.receiver), trip.project && key(trip.receiver, trip.project)]
        .map(id => (id ? this.lines.get(id) : undefined)).filter(line => line !== undefined);
      if (!legs.length) continue;
      if (!this.moving) {
        for (const line of legs) {
          // Red while it is lit if any of them went wrong, also when a good one comes after
          line.bad = !trip.ok || (line.bad && line.litUntil > now);
          line.litUntil = now + LIT_MS;
        }
        continue;
      }
      if (this.trips.length >= MAX_TRIPS) break;
      const color = !trip.ok ? BAD : trip.project ? (this.nodes.get(trip.project)?.color ?? WHITE) : WHITE;
      const [ball, tail] = [this.sprite('dot', WHITE, 0.55), this.sprite('glow', color, 1.9)];
      ball.visible = tail.visible = false;
      this.scene.add(ball, tail);
      this.trips.push({ ball, tail, legs, startsAt: now + delay });
      delay += GAP_MS;
    }
    this.dimLater();
    this.paint();
    this.ask();
  }

  dispose(): void {
    this.gone = true;
    if (this.frame !== null) cancelAnimationFrame(this.frame);
    if (this.dimTimer !== null) clearTimeout(this.dimTimer);
    for (const clean of this.cleanups) clean();
    this.dropTrips();
    for (const [id, line] of this.lines) this.removeLine(id, line);
    for (const [id, node] of this.nodes) this.removeNode(id, node);
    for (const ring of this.rings) ring.material.dispose();
    for (const points of [this.stream, this.specks]) {
      points.geometry.dispose();
      points.material.dispose();
    }
    for (const thing of [this.headShape, this.circle, ...Object.values(this.pictures)]) thing.dispose();
    this.renderer.dispose();
    this.renderer.forceContextLoss(); // gives the card's memory back now, not when the browser gets to it
    this.renderer.domElement.remove();
    this.labels.remove();
  }

  // ── Building ──

  private sprite(picture: keyof NexusScene['pictures'], color: Color, size: number, opacity = 1): Sprite {
    const sprite = new Sprite(new SpriteMaterial({ map: this.pictures[picture], color, opacity, blending: AdditiveBlending, depthTest: false, depthWrite: false }));
    sprite.scale.setScalar(size);
    return sprite;
  }

  private points(size: number, opacity: number): Points<BufferGeometry, PointsMaterial> {
    const points = new Points(new BufferGeometry(), new PointsMaterial({
      map: this.pictures.dot, size, opacity, vertexColors: true, blending: AdditiveBlending, depthTest: false, depthWrite: false, transparent: true,
    }));
    points.frustumCulled = false; // its places change without its bounds being worked out again
    this.scene.add(points);
    return points;
  }

  // Room for this many points. The places and colors are then written into it
  private room(points: Points<BufferGeometry, PointsMaterial>, count: number): void {
    if (points.geometry.getAttribute('position')?.count === count) return;
    points.geometry.dispose();
    points.geometry = new BufferGeometry();
    points.geometry.setAttribute('position', new BufferAttribute(new Float32Array(count * 3), 3));
    points.geometry.setAttribute('color', new BufferAttribute(new Float32Array(count * 3), 3));
  }

  private loop(color: Color, opacity: number): LineLoop<BufferGeometry, LineBasicMaterial> {
    return new LineLoop(this.circle, new LineBasicMaterial({ color, opacity, transparent: true, blending: AdditiveBlending, depthTest: false, depthWrite: false }));
  }

  private addRing(height: number, radius: number, opacity: number): void {
    const ring = this.loop(LINK, opacity);
    ring.position.y = height;
    ring.scale.setScalar(radius);
    this.rings.push(ring);
    this.scene.add(ring);
  }

  private setNode(thing: Thing): void {
    let node = this.nodes.get(thing.id);
    if (!node) {
      const label = document.createElement('div');
      Object.assign(label.style, { position: 'absolute', left: '0', top: '0', textAlign: 'center', whiteSpace: 'nowrap', lineHeight: '1.35', color: 'var(--text-primary)', textShadow: '0 0 4px #05080F, 0 0 9px #05080F', transition: 'opacity 0.35s' });
      const [nameLine, stateLine, waitLine] = ['div', 'div', 'div'].map(() => document.createElement('div'));
      nameLine.style.fontWeight = '600';
      Object.assign(stateLine.style, { fontSize: '0.9em', color: 'var(--text-secondary)' });
      Object.assign(waitLine.style, { fontSize: '0.9em', fontWeight: '600', color: WAITING_COLOR });
      const [dotMark, wordMark] = [document.createElement('span'), document.createElement('span')];
      Object.assign(dotMark.style, { display: 'inline-block', width: '0.55em', height: '0.55em', borderRadius: '50%', marginRight: '0.4em' });
      stateLine.append(dotMark, wordMark);
      label.append(nameLine, stateLine, waitLine);
      this.labels.append(label);
      const [glow, glass, heart, halo] = [this.sprite('glow', thing.color, 1), this.sprite('glass', thing.color, 1), this.sprite('dot', WHITE, 1), this.sprite('ring', WAITS, 1)];
      const orbit = thing.kind === 'project' ? this.loop(thing.color, 0.8) : null;
      if (orbit) {
        orbit.rotation.set(0.5 + scatter(this.nodes.size) * 0.5, 0, scatter(this.nodes.size + 50) - 0.5);
        this.scene.add(orbit);
      }
      this.scene.add(glow, glass, heart, halo);
      node = {
        ...thing, glow, glass, heart, halo, orbit, label, nameLine, stateLine, waitLine, dotMark, wordMark,
        box: { x: 0, y: 0, w: 0, h: 0, shown: false }, measured: false, flashAt: -Infinity, dim: 1,
      };
      this.nodes.set(thing.id, node);
    }
    Object.assign(node, thing, { measured: false });
    for (const part of [node.glow, node.glass, node.heart, node.halo, node.orbit]) part?.position.copy(thing.at);
    node.glow.material.color.copy(thing.color);
    node.glass.material.color.copy(thing.color);
    node.orbit?.material.color.copy(thing.color);
    node.nameLine.textContent = thing.name;
    node.wordMark.textContent = thing.word;
    node.dotMark.style.background = thing.dot;
    node.waitLine.textContent = thing.waiting ? `${thing.waiting} ${thing.waiting === 1 ? 'waits' : 'wait'} for your OK` : '';
  }

  private removeNode(id: string, node: Node): void {
    for (const part of [node.glow, node.glass, node.heart, node.halo, node.orbit]) {
      if (!part) continue;
      this.scene.remove(part);
      part.material.dispose();
    }
    node.label.remove();
    this.nodes.delete(id);
  }

  private setLine(link: NexusLink, map: NexusMap): void {
    const id = key(link.sender, link.receiver);
    const [from, to] = [this.nodes.get(link.sender), this.nodes.get(link.receiver)];
    if (!from || !to) return;
    const curve = linkCurve(from.at, to.at, GAP[from.kind], GAP[to.kind]);
    let line = this.lines.get(id);
    // A project finds another place when one comes or goes
    if (line && line.curve.v2.distanceTo(curve.v2) > 1e-6) {
      this.removeLine(id, line);
      line = undefined;
    }
    if (!line) {
      const look = () => new MeshBasicMaterial({ transparent: true, blending: AdditiveBlending, depthTest: false, depthWrite: false });
      const tube = new Mesh(this.tubeOf(curve, link.count), look());
      const head = new Mesh(this.headShape, look());
      head.position.copy(curve.getPointAt(0.98));
      head.quaternion.setFromUnitVectors(new Vector3(0, 1, 0), curve.getTangentAt(0.98));
      const side = new Vector3().subVectors(curve.v2, curve.v0).cross(new Vector3(0, 1, 0)).normalize();
      line = { link, curve, side, color: LINK, tube, head, dots: [], litUntil: 0, bad: false, dim: 1 };
      this.scene.add(tube, head);
      this.lines.set(id, line);
    } else if (line.link.count !== link.count) {
      line.tube.geometry.dispose();
      line.tube.geometry = this.tubeOf(line.curve, link.count);
    }
    line.link = link;
    line.color = to.kind === 'project' ? to.color : LINK;
    line.dots = this.dotsOf(link, map, to);
  }

  // One for each event of the last 15 minutes, in its project's color, and more while work runs there
  private dotsOf(link: NexusLink, map: NexusMap, to: Node): Dot[] {
    const late = Object.entries(link.lately).sort(([a], [b]) => (a < b ? -1 : 1));
    const all = late.reduce((sum, [, count]) => sum + count, 0);
    const groups = late.map(([project, count], place) => ({
      place, color: this.nodes.get(project)?.color ?? WHITE,
      dots: all <= MAX_DOTS ? count : Math.max(1, Math.floor((count / all) * MAX_DOTS)), // too many: each its share
    }));
    // At least one each can come to more than that: the biggest give way
    for (let over = groups.reduce((sum, g) => sum + g.dots, 0) - MAX_DOTS; over > 0; over--) groups.reduce((a, b) => (b.dots > a.dots ? b : a)).dots--;
    if (link.running) groups.push({ place: 50, color: to.kind === 'project' ? to.color : WHITE, dots: RUNNING_DOTS });
    // Spread by the golden ratio: a dot keeps its place when another comes or goes
    return groups.flatMap(({ place, color, dots }) => Array.from({ length: dots }, (_, i): Dot => ({
      color, offset: (scatter(place) + i * 0.6180339887) % 1,
      side: (scatter(i + place + 100) - 0.5) * 0.34, up: (scatter(i + place + 200) - 0.5) * 0.34,
    })));
  }

  // The day's events in the ball, as many of each project's color as it had, and never none
  private setSpecks(map: NexusMap): void {
    const shown = Math.min(MAX_SPECKS, map.numbers.day);
    // The busiest last: rounded up they can come to more than is shown, and then it is the one to give way
    const colors = [...map.projects].sort((a, b) => a.events - b.events).flatMap(p => Array<Color>(Math.ceil((p.events * shown) / Math.max(1, map.numbers.day))).fill(new Color(projectColor(p.color))));
    this.room(this.specks, shown);
    const [places, tints] = [this.specks.geometry.getAttribute('position'), this.specks.geometry.getAttribute('color')];
    for (let i = 0; i < shown; i++) {
      const [high, round, out] = [scatter(i) * 2 - 1, scatter(i + 1000) * Math.PI * 2, CORE_SIZE * (0.3 + 0.6 * Math.cbrt(scatter(i + 2000)))];
      const flat = Math.sqrt(1 - high * high);
      places.setXYZ(i, Math.cos(round) * flat * out, high * out, Math.sin(round) * flat * out);
      const color = colors[i] ?? ICE;
      tints.setXYZ(i, color.r, color.g, color.b);
    }
    places.needsUpdate = tints.needsUpdate = true;
  }

  private tubeOf(curve: QuadraticBezierCurve3, count: number): TubeGeometry {
    return new TubeGeometry(curve, 24, 0.012 + Math.min(0.03, Math.log10(1 + count) * 0.01), 5);
  }

  private removeLine(id: string, line: Line): void {
    for (const trip of this.trips.filter(t => t.legs.includes(line))) this.removeTrip(trip);
    this.scene.remove(line.tube, line.head);
    line.tube.geometry.dispose();
    line.tube.material.dispose();
    line.head.material.dispose();
    this.lines.delete(id);
  }

  private removeTrip(trip: Trip): void {
    this.scene.remove(trip.ball, trip.tail);
    trip.ball.material.dispose();
    trip.tail.material.dispose();
    this.trips = this.trips.filter(t => t !== trip);
  }

  private dropTrips(): void {
    for (const trip of [...this.trips]) this.removeTrip(trip);
    this.ask();
  }

  private calm(): void {
    for (const line of this.lines.values()) line.litUntil = 0;
    this.dimLater();
    this.paint();
    this.dropTrips();
  }

  // ── Looks: what is picked, lit or dimmed ──

  private paint(): void {
    const now = performance.now();
    const mine = this.selected && this.nodes.has(this.selected) ? this.selected : null;
    const near = new Set<string>(mine ? [mine] : []);
    for (const line of this.lines.values()) {
      const { link, tube, head, litUntil, bad, color } = line;
      const picked = mine !== null && (link.sender === mine || link.receiver === mine);
      if (picked) near.add(link.sender).add(link.receiver);
      const lit = litUntil > now;
      line.dim = mine === null || picked ? 1 : 0.12;
      for (const material of [tube.material, head.material]) {
        material.color.copy(lit ? (bad ? BAD : WHITE) : color);
        material.opacity = lit ? 1 : (link.running ? 0.75 : 0.42) * (picked ? 1.6 : 1) * line.dim;
      }
    }
    for (const [id, node] of this.nodes) node.dim = mine === null || near.has(id) ? 1 : 0.25;
  }

  private dimLater(): void {
    if (this.dimTimer !== null) clearTimeout(this.dimTimer);
    this.dimTimer = null;
    const now = performance.now();
    const next = Math.min(...[...this.lines.values()].map(l => l.litUntil).filter(until => until > now));
    if (next === Infinity) return;
    this.dimTimer = setTimeout(() => {
      this.paint();
      this.ask();
      this.dimLater(); // each line goes out at its own time
    }, next - now + 20);
  }

  // ── Turning, picking and flying ──

  private listen<K extends string>(target: EventTarget, name: K, run: (e: Event) => void): void {
    target.addEventListener(name, run);
    this.cleanups.push(() => target.removeEventListener(name, run));
  }

  private listenToTurning(canvas: HTMLCanvasElement): void {
    let from: { id: number; x: number; y: number; moved: boolean } | null = null;
    this.listen(canvas, 'pointerdown', e => {
      const p = e as PointerEvent;
      if (from || p.button !== 0) return;
      from = { id: p.pointerId, x: p.clientX, y: p.clientY, moved: false };
      this.held = true;
      canvas.setPointerCapture(p.pointerId);
      canvas.style.cursor = 'grabbing';
    });
    this.listen(canvas, 'pointermove', e => {
      const p = e as PointerEvent;
      if (!from) {
        canvas.style.cursor = this.at(p.clientX, p.clientY) ? 'pointer' : 'grab';
        return;
      }
      if (p.pointerId !== from.id) return;
      const dx = p.clientX - from.x;
      const dy = p.clientY - from.y;
      if (!from.moved && Math.hypot(dx, dy) < 5) return; // a tap that shook
      from.moved = true;
      from.x = p.clientX;
      from.y = p.clientY;
      this.goal.turn = this.goal.tilt = null; // your hand wins
      this.view.turn -= dx * 0.006;
      this.view.tilt = Math.min(TILT.max, Math.max(TILT.min, this.view.tilt + dy * 0.005));
      if (!this.selected) {
        // At once, as the tilt is. What is left of a flight back goes on
        const far = this.wholeFar();
        this.view.far += far - this.goal.far;
        this.goal.far = far;
      }
      this.ask();
    });
    const end = (e: Event) => {
      const p = e as PointerEvent;
      if (!from || p.pointerId !== from.id) return;
      const tapped = !from.moved && e.type === 'pointerup';
      if (from.moved) this.turnedAt = performance.now();
      from = null;
      this.held = false;
      canvas.style.cursor = 'grab';
      if (tapped) this.on.select(this.at(p.clientX, p.clientY));
    };
    this.listen(canvas, 'pointerup', end);
    this.listen(canvas, 'pointercancel', end);
  }

  // The module or project at this place on the screen: the nearest one under it, else the one whose name
  // is, else the closest within a fingertip
  private at(clientX: number, clientY: number): string | null {
    const canvas = this.renderer.domElement.getBoundingClientRect();
    const [x, y] = [clientX - canvas.left, clientY - canvas.top];
    const { clientHeight: height } = this.box;
    let under: { id: string; depth: number } | null = null;
    let close: { id: string; away: number } | null = null;
    let named: { id: string; depth: number } | null = null;
    for (const [id, node] of this.nodes) {
      const depth = this.camera.position.distanceTo(node.at);
      const spot = this.onScreen(node.at);
      if (!spot) continue;
      const away = Math.hypot(spot.x - x, spot.y - y);
      if (away < (node.size / depth / HALF) * (height / 2) && (!under || depth < under.depth)) under = { id, depth };
      if (away < 32 && (!close || away < close.away)) close = { id, away };
      const { box } = node;
      if (box.shown && x >= box.x && x <= box.x + box.w && y >= box.y && y <= box.y + box.h && (!named || depth < named.depth)) named = { id, depth };
    }
    return (under ?? named ?? close)?.id ?? null;
  }

  // In pixels of the box, or null behind the camera
  private onScreen(at: Vector3): { x: number; y: number } | null {
    const spot = at.clone().project(this.camera);
    if (spot.z > 1) return null;
    return { x: ((spot.x + 1) / 2) * this.box.clientWidth, y: ((1 - spot.y) / 2) * this.box.clientHeight };
  }

  private aim(): void {
    const node = this.selected ? this.nodes.get(this.selected) : undefined;
    const { goal } = this;
    if (!node) {
      goal.to.copy(HOME);
      goal.turn = null;
      goal.tilt = START.tilt;
      goal.far = this.wholeFar();
      return;
    }
    goal.to.copy(node.at);
    goal.far = this.nearFar(node);
    goal.tilt = 0.25;
    // From outside, with the rest of the map behind it, by the shorter way round
    goal.turn = null;
    if (node.kind !== 'core') {
      const way = Math.atan2(node.at.x, node.at.z) + 0.35 - this.view.turn;
      goal.turn = this.view.turn + Math.atan2(Math.sin(way), Math.cos(way));
    }
  }

  // All of the map, as far as it is tilted or soon will be
  private wholeFar(): number {
    const spots = [...this.nodes.values()].map(({ at }): Spot => [at.x, at.y, at.z]);
    return cameraDistance(spots, this.freeWidth(), this.box.clientHeight, this.goal.tilt ?? this.view.tilt);
  }

  // Farther back in a narrow picture, so that all of it still fits the width
  private nearFar(node: Node): number {
    return NEAR[node.kind] * Math.max(1, 0.9 / (this.freeWidth() / Math.max(1, this.box.clientHeight)));
  }

  // What the numbers at the sides leave free, in pixels
  private freeWidth(): number {
    const width = this.box.clientWidth;
    return Math.max(1, width * 0.3, width - 2 * this.aside);
  }

  // One step nearer to where the camera is going. Returns whether it is still on its way
  private fly(seconds: number): boolean {
    const { view, goal } = this;
    const step = this.moving ? 1 - Math.exp(-seconds * 3) : 1; // where nothing may move it is there at once
    const near = (from: number, to: number) => (Math.abs(to - from) < 0.002 ? to : from + (to - from) * step);
    view.far = near(view.far, goal.far);
    view.to.set(near(view.to.x, goal.to.x), near(view.to.y, goal.to.y), near(view.to.z, goal.to.z));
    if (goal.turn !== null) view.turn = near(view.turn, goal.turn);
    if (goal.tilt !== null) view.tilt = near(view.tilt, goal.tilt);
    if (goal.turn === view.turn) goal.turn = null;
    if (goal.tilt === view.tilt) goal.tilt = null;
    return goal.turn !== null || goal.tilt !== null || view.far !== goal.far || !view.to.equals(goal.to);
  }

  // ── Drawing ──

  private fit(): void {
    const { clientWidth: width, clientHeight: height } = this.box;
    if (!width || !height) return;
    const picked = this.selected ? this.nodes.get(this.selected) : undefined;
    this.goal.far = picked ? this.nearFar(picked) : this.wholeFar();
    if (this.view.far === 0) this.view.far = this.goal.far;
  }

  private resize(): void {
    const { clientWidth: width, clientHeight: height } = this.box;
    if (!width || !height) return;
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.5, Math.sqrt(MAX_PIXELS / (width * height))));
    this.renderer.setSize(width, height, false);
    this.labels.style.fontSize = `${Math.round(Math.min(24, Math.max(12, height / 62)))}px`; // read from a sofa on a TV
    for (const node of this.nodes.values()) node.measured = false;
    if (this.nodes.size) this.fit();
    this.ask();
  }

  private ask(): void {
    if (this.frame !== null || this.gone || !this.inView) return;
    this.frame = requestAnimationFrame(this.draw);
  }

  private draw = (now: number): void => {
    this.frame = null;
    if (this.gone) return;
    if (now - this.drawnAt < FRAME_MS - 2) { // the screen is faster than FRAME_MS: this one is left out
      this.ask();
      return;
    }
    const seconds = Math.min(0.1, (now - this.drawnAt) / 1000);
    this.drawnAt = now;
    const { clientWidth: width, clientHeight: height } = this.box;
    if (!width || !height) return;
    const flying = this.fly(seconds);
    if (this.moving) {
      this.clock += seconds;
      if (!this.held && !this.selected && this.goal.turn === null && now - this.turnedAt > REST_MS) this.view.turn += DRIFT * seconds;
    }
    this.moveTrips(now);
    this.placeDots();
    this.specks.rotation.y = this.clock * 0.06;
    for (const node of this.nodes.values()) this.light(node, now);
    placeCamera(this.camera, width / height, this.view);
    this.renderer.render(this.scene, this.camera);
    this.placeLabels(width);
    if (this.moving || flying) this.ask();
  };

  private moveTrips(now: number): void {
    for (const trip of [...this.trips]) {
      const along = (now - trip.startsAt) / TRIP_MS;
      if (along < 0) continue;
      const leg = Math.floor(along);
      if (leg > 0) this.arrive(trip.legs[Math.min(leg, trip.legs.length) - 1], now, trip);
      if (leg >= trip.legs.length) {
        this.removeTrip(trip);
        continue;
      }
      const part = along - leg;
      const at = trip.legs[leg].curve.getPoint(part * part * (3 - 2 * part));
      trip.ball.visible = trip.tail.visible = true;
      trip.ball.position.copy(at);
      trip.tail.position.copy(at);
    }
  }

  // What an event reaches flares up for a moment
  private arrive(line: Line, now: number, trip: Trip): void {
    const node = this.nodes.get(line.link.receiver);
    const at = trip.startsAt + (trip.legs.indexOf(line) + 1) * TRIP_MS;
    if (node && at > node.flashAt && at <= now) node.flashAt = at;
  }

  private placeDots(): void {
    const count = [...this.lines.values()].reduce((sum, line) => sum + line.dots.length, 0) * TAIL;
    this.room(this.stream, count);
    const [places, tints] = [this.stream.geometry.getAttribute('position'), this.stream.geometry.getAttribute('color')];
    let i = 0;
    for (const { dots, curve, side, link, dim } of this.lines.values()) {
      const { v0, v1, v2 } = curve;
      const lap = link.running ? LAP / 2 : LAP;
      for (const dot of dots) {
        const head = (dot.offset + this.clock / lap) % 1;
        for (let t = 0; t < TAIL; t++, i++) {
          const u = Math.max(0, head - t * 0.014);
          const [a, b, c] = [(1 - u) * (1 - u), 2 * u * (1 - u), u * u];
          const wide = 4 * u * (1 - u); // together at the ends, apart on the way
          places.setXYZ(i,
            a * v0.x + b * v1.x + c * v2.x + side.x * dot.side * wide,
            a * v0.y + b * v1.y + c * v2.y + dot.up * wide,
            a * v0.z + b * v1.z + c * v2.z + side.z * dot.side * wide);
          const strong = dim * 0.55 ** t * Math.min(1, head * 10, (1 - head) * 10);
          tints.setXYZ(i, dot.color.r * strong, dot.color.g * strong, dot.color.b * strong);
        }
      }
    }
    places.needsUpdate = tints.needsUpdate = true;
  }

  private light(node: Node, now: number): void {
    const { glow, glass, heart, halo, orbit, size, dim } = node;
    const breath = node.working && this.moving ? 0.5 + 0.5 * Math.sin(this.clock * 2.4) : 0;
    const flash = Math.exp(-Math.max(0, now - node.flashAt) / 350);
    const bright = (node.bright + 0.35 * breath + 0.9 * flash) * dim;
    const core = node.kind === 'core';
    glass.scale.setScalar((size * 2) / RIM);
    glass.material.opacity = Math.min(1, core ? 0.55 + 0.45 * bright : bright) * (core ? dim : 1);
    glow.scale.setScalar(size * (core ? 4.2 : 6) * (1 + 0.12 * breath + 0.4 * flash));
    glow.material.opacity = Math.min(1, (core ? 0.5 : 0.6) * bright);
    heart.scale.setScalar(size * (core ? 1.5 : node.kind === 'project' ? 1.5 : 1.1) * (1 + 0.3 * flash));
    heart.material.opacity = Math.min(1, bright);
    if (orbit) {
      orbit.scale.setScalar(size * 1.9);
      orbit.material.opacity = Math.min(1, 0.7 * bright);
    }
    // Orange, and nothing else is: it waits for you
    halo.visible = node.waiting > 0;
    halo.scale.setScalar(((size * 2) / RIM) * (core ? 1.14 : 1.75) * (this.moving ? 1 + 0.06 * Math.sin(this.clock * 3) : 1));
    halo.material.opacity = Math.max(0.35, dim);
  }

  // Under what they name. Where two cross, the nearer one is read and the other steps back; what you picked
  // and what waits for you come first
  private placeLabels(width: number): void {
    const shown: Node['box'][] = [];
    const nodes = [...this.nodes.values()].map(node => ({ node, depth: this.camera.position.distanceTo(node.at) }));
    const first = ({ node }: { node: Node }) => (node.id === this.selected ? 2 : node.waiting ? 1 : 0);
    nodes.sort((a, b) => first(b) - first(a) || a.depth - b.depth);
    for (const { node } of nodes) {
      const { label, box } = node;
      const below = node.at.clone();
      below.y -= node.size * (node.waiting ? 1.5 : 1.1) + 0.1;
      const spot = this.onScreen(below);
      box.shown = false;
      label.style.display = spot && width >= TINY ? '' : 'none';
      if (!spot || width < TINY) continue;
      if (!node.measured) {
        node.stateLine.style.display = width < NARROW || node.waiting ? 'none' : '';
        node.waitLine.style.display = width < NARROW || !node.waiting ? 'none' : '';
        node.nameLine.style.color = width < NARROW && node.waiting ? WAITING_COLOR : '';
        box.w = label.offsetWidth || 0;
        box.h = label.offsetHeight || 0;
        node.measured = true;
      }
      box.x = spot.x - box.w / 2;
      box.y = spot.y;
      label.style.transform = `translate(${box.x.toFixed(1)}px, ${box.y.toFixed(1)}px)`;
      const free = !shown.some(o => box.x < o.x + o.w && o.x < box.x + box.w && box.y < o.y + o.h && o.y < box.y + box.h);
      if (free) shown.push(box);
      box.shown = free && box.w > 0;
      label.style.opacity = String(free ? (node.dim < 1 ? 0.35 : 1) : 0.08);
    }
  }
}
