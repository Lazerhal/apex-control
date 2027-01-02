// Draws the Nexus map with three.js. Loaded only when the map is shown (components/nexus-view.tsx), so
// no other page carries the library.
//
// It draws on demand: a frame is drawn when something changed, a trip is on its way or the map is being
// turned, and never otherwise. Nothing here moves by itself, so a map where nothing happens costs nothing.
import {
  BufferGeometry, Color, ConeGeometry, DirectionalLight, Group, HemisphereLight, IcosahedronGeometry, LineBasicMaterial,
  LineLoop, Mesh, MeshBasicMaterial, MeshStandardMaterial, PerspectiveCamera, QuadraticBezierCurve3, Raycaster, Scene,
  SphereGeometry, TubeGeometry, Vector2, Vector3, WebGLRenderer,
} from 'three';
import { STATES, spotOf, type NexusLink, type NexusMap, type NexusModule, type NexusTrip } from './nexus';

const FRAME_MS = 1000 / 30; // enough for a trip to glide, at half the work of 60
const TRIP_MS = 1600;
const GAP_MS = 180; // between trips that came together
const MAX_TRIPS = 30;
const LIT_MS = 5000; // how long a link stays lit when nothing may travel
const LINK_COLOR = new Color('#5B6B86');
const LIT_COLOR = new Color('#E5EDFB');
const BAD_COLOR = new Color('#EF4444');
// Where the camera starts, and how far it may be tilted
export const START = { turn: 0.1, tilt: 0.37 };
export const TILT = { min: -0.2, max: 1.1 };
const NARROW = 480; // pixels: below this, only names fit beside each other; the color still says the state
const TINY = 280; // below this not even names fit: they are in the list

type Node = { mesh: Mesh<IcosahedronGeometry, MeshStandardMaterial>; label: HTMLDivElement; line: HTMLDivElement; dot: HTMLSpanElement; word: HTMLSpanElement; at: Vector3; size: number };
type Line = { link: NexusLink; curve: QuadraticBezierCurve3; tube: Mesh<TubeGeometry, MeshBasicMaterial>; head: Mesh<ConeGeometry, MeshBasicMaterial>; litUntil: number; bad: boolean };
type Trip = { ball: Mesh<SphereGeometry, MeshBasicMaterial>; line: Line; startsAt: number };

const key = (sender: string, receiver: string) => `${sender}>${receiver}`;

// How far back the camera stands so that the whole map fits the width too
export function cameraDistance(aspect: number): number {
  return 15 * Math.max(1, 1.6 / Math.max(aspect, 0.1));
}

export function placeCamera(camera: PerspectiveCamera, aspect: number, turn: number, tilt: number): void {
  // A little farther back the more it is turned or looked down on: the modules then reach wider
  const far = cameraDistance(aspect) * (1 + 0.3 * (1 - Math.cos(turn - START.turn)) + 0.6 * Math.max(0, tilt - START.tilt));
  camera.aspect = aspect;
  camera.position.set(Math.sin(turn) * Math.cos(tilt) * far, Math.sin(tilt) * far, Math.cos(turn) * Math.cos(tilt) * far);
  camera.lookAt(0, 0, 0);
  camera.updateProjectionMatrix();
  camera.updateMatrixWorld();
}

// Bowed upward and a little to the sender's right, so that the way back is a line of its own
export function linkCurve(from: Vector3, to: Vector3): QuadraticBezierCurve3 {
  const way = to.clone().sub(from);
  const side = new Vector3(-way.z, 0, way.x).normalize().multiplyScalar(0.12 * way.length());
  const middle = from.clone().add(to).multiplyScalar(0.5).add(side);
  middle.y += 0.1 * way.length();
  return new QuadraticBezierCurve3(from.clone(), middle, to.clone());
}

export class NexusScene {
  private renderer: WebGLRenderer;
  private scene = new Scene();
  private camera = new PerspectiveCamera(42, 1, 0.1, 400);
  private solid = new IcosahedronGeometry(1, 1);
  private ballShape = new SphereGeometry(0.13, 12, 8);
  private headShape = new ConeGeometry(0.1, 0.3, 8);
  private rings: LineLoop<BufferGeometry, LineBasicMaterial>[] = [];
  private nodes = new Map<string, Node>();
  private lines = new Map<string, Line>();
  private linksGroup = new Group();
  private trips: Trip[] = [];
  private labels: HTMLDivElement;
  private moving = true;
  private selected: string | null = null;
  private turn = START.turn;
  private tilt = START.tilt;
  private frame: number | null = null;
  private drawnAt = 0;
  private dimTimer: ReturnType<typeof setTimeout> | null = null;
  private inView = true;
  private gone = false;
  private cleanups: (() => void)[] = [];

  constructor(private box: HTMLElement, private on: { select: (id: string | null) => void; lost: () => void }) {
    // A device that would draw this on its processor gets the list instead: that is slower for everything
    // else on it. Throws where there is no WebGL at all
    this.renderer = new WebGLRenderer({ antialias: true, alpha: true, powerPreference: 'low-power', failIfMajorPerformanceCaveat: true });
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.5));
    const canvas = this.renderer.domElement;
    Object.assign(canvas.style, { position: 'absolute', inset: '0', width: '100%', height: '100%', display: 'block', cursor: 'grab', touchAction: 'pan-y' });
    this.labels = document.createElement('div');
    Object.assign(this.labels.style, { position: 'absolute', inset: '0', overflow: 'hidden', pointerEvents: 'none' });
    box.append(canvas, this.labels);

    const sun = new DirectionalLight('#ffffff', 2.2);
    sun.position.set(4, 9, 7);
    this.scene.add(new HemisphereLight('#cfe0ff', '#1a2235', 1.5), sun, this.linksGroup);
    for (const [height, radius] of [[3.6, 4.1], [0, 6.2], [-3.4, 4.2]]) this.addRing(height, radius);

    this.listen(canvas, 'webglcontextlost', e => {
      e.preventDefault();
      if (!this.gone) this.on.lost();
    });
    this.listenToTurning(canvas);
    // A hidden tab: what was on its way or lit would otherwise go on when it is looked at again
    this.listen(document, 'visibilitychange', () => {
      if (document.hidden) this.calm();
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
    map.modules.forEach((module, index) => this.setNode(module, index));
    for (const [id, node] of this.nodes) {
      if (map.modules.some(m => m.id === id)) continue;
      this.scene.remove(node.mesh);
      node.mesh.material.dispose();
      node.label.remove();
      this.nodes.delete(id);
    }
    const wanted = new Set(map.links.map(l => key(l.sender, l.receiver)));
    for (const [id, line] of this.lines) if (!wanted.has(id)) this.removeLine(id, line);
    for (const link of map.links) this.setLine(link);
    this.paint();
    this.ask();
  }

  setMoving(moving: boolean): void {
    if (this.moving === moving) return;
    this.moving = moving;
    if (!moving) this.dropTrips();
  }

  select(id: string | null): void {
    if (this.selected === id) return;
    this.selected = id;
    this.paint();
    this.ask();
  }

  travel(trips: NexusTrip[]): void {
    if (!this.inView) return;
    const now = performance.now();
    let delay = 0;
    for (const trip of trips) {
      const line = trip.sender ? this.lines.get(key(trip.sender, trip.receiver)) : undefined;
      if (!line) continue;
      if (!this.moving) {
        // Red while it is lit if any of them went wrong, also when a good one comes after
        line.bad = !trip.ok || (line.bad && line.litUntil > now);
        line.litUntil = now + LIT_MS;
        continue;
      }
      if (this.trips.length >= MAX_TRIPS) break;
      const ball = new Mesh(this.ballShape, new MeshBasicMaterial({ color: trip.ok ? LIT_COLOR : BAD_COLOR }));
      ball.visible = false;
      this.scene.add(ball);
      this.trips.push({ ball, line, startsAt: now + delay });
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
    for (const node of this.nodes.values()) node.mesh.material.dispose();
    for (const ring of this.rings) {
      ring.geometry.dispose();
      ring.material.dispose();
    }
    for (const shape of [this.solid, this.ballShape, this.headShape]) shape.dispose();
    this.renderer.dispose();
    this.renderer.forceContextLoss(); // gives the card's memory back now, not when the browser gets to it
    this.renderer.domElement.remove();
    this.labels.remove();
  }

  // ── Building ──

  private addRing(height: number, radius: number): void {
    const points = Array.from({ length: 96 }, (_, i) => {
      const a = (i / 96) * Math.PI * 2;
      return new Vector3(Math.cos(a) * radius, height, Math.sin(a) * radius);
    });
    const ring = new LineLoop(new BufferGeometry().setFromPoints(points), new LineBasicMaterial({ color: '#374151', transparent: true, opacity: 0.55 }));
    this.rings.push(ring);
    this.scene.add(ring);
  }

  private setNode(module: NexusModule, index: number): void {
    let node = this.nodes.get(module.id);
    if (!node) {
      const at = new Vector3(...spotOf(module.id, index));
      const mesh = new Mesh(this.solid, new MeshStandardMaterial({ roughness: 0.45, metalness: 0.15, flatShading: true }));
      mesh.position.copy(at);
      mesh.userData.id = module.id;
      const label = document.createElement('div');
      Object.assign(label.style, { position: 'absolute', left: '0', top: '0', textAlign: 'center', whiteSpace: 'nowrap', fontSize: '12px', lineHeight: '1.35', color: 'var(--text-primary)', textShadow: '0 0 4px var(--bg-base), 0 0 8px var(--bg-base)' });
      const name = document.createElement('div');
      name.textContent = module.name;
      name.style.fontWeight = '600';
      const line = document.createElement('div');
      line.style.fontSize = '11px';
      line.style.color = 'var(--text-secondary)';
      const dot = document.createElement('span');
      Object.assign(dot.style, { display: 'inline-block', width: '7px', height: '7px', borderRadius: '50%', marginRight: '5px' });
      const word = document.createElement('span');
      line.append(dot, word);
      label.append(name, line);
      this.labels.append(label);
      node = { mesh, label, line, dot, word, at, size: 0 };
      this.nodes.set(module.id, node);
      this.scene.add(mesh);
    }
    // Bigger with more events, and never so big that it hides what is behind it
    node.size = (module.id === 'core' ? 0.75 : 0.42) + Math.min(0.3, Math.log10(1 + module.events) * 0.1);
    const state = STATES[module.state] ?? STATES.quiet;
    node.mesh.material.color.set(state.color);
    node.mesh.scale.setScalar(node.size);
    node.dot.style.background = state.color;
    node.word.textContent = state.label;
  }

  private setLine(link: NexusLink): void {
    const id = key(link.sender, link.receiver);
    const from = this.nodes.get(link.sender);
    const to = this.nodes.get(link.receiver);
    if (!from || !to) return;
    const old = this.lines.get(id);
    if (old) {
      if (old.link.count !== link.count) {
        old.tube.geometry.dispose();
        old.tube.geometry = this.tubeOf(old.curve, link.count);
      }
      old.link = link;
      this.placeHead(old, to.size);
      return;
    }
    const curve = linkCurve(from.at, to.at);
    const look = () => new MeshBasicMaterial({ transparent: true, depthWrite: false });
    const tube = new Mesh(this.tubeOf(curve, link.count), look());
    const head = new Mesh(this.headShape, look());
    const line: Line = { link, curve, tube, head, litUntil: 0, bad: false };
    this.placeHead(line, to.size);
    this.linksGroup.add(tube, head);
    this.lines.set(id, line);
  }

  // Just before the receiver, which grows with its events
  private placeHead({ curve, head }: Line, size: number): void {
    const end = Math.max(0.5, 1 - (size + 0.3) / curve.getLength());
    head.position.copy(curve.getPointAt(end));
    head.quaternion.setFromUnitVectors(new Vector3(0, 1, 0), curve.getTangentAt(end));
  }

  private tubeOf(curve: QuadraticBezierCurve3, count: number): TubeGeometry {
    return new TubeGeometry(curve, 24, 0.018 + Math.min(0.05, Math.log10(1 + count) * 0.016), 6);
  }

  private removeLine(id: string, line: Line): void {
    for (const trip of this.trips.filter(t => t.line === line)) this.removeTrip(trip);
    this.linksGroup.remove(line.tube, line.head);
    line.tube.geometry.dispose();
    line.tube.material.dispose();
    line.head.material.dispose();
    this.lines.delete(id);
  }

  private removeTrip(trip: Trip): void {
    this.scene.remove(trip.ball);
    trip.ball.material.dispose();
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
    const mine = this.selected;
    const near = new Set<string>(mine ? [mine] : []);
    for (const { link, tube, head, litUntil, bad } of this.lines.values()) {
      const picked = mine !== null && (link.sender === mine || link.receiver === mine);
      if (picked) near.add(link.sender).add(link.receiver);
      const lit = litUntil > now;
      for (const material of [tube.material, head.material]) {
        material.color.copy(lit ? (bad ? BAD_COLOR : LIT_COLOR) : picked ? LIT_COLOR : LINK_COLOR);
        material.opacity = lit ? 1 : mine === null ? 0.6 : picked ? 0.9 : 0.15;
      }
    }
    for (const [id, node] of this.nodes) node.label.style.opacity = mine === null || near.has(id) ? '1' : '0.35';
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

  // ── Turning and picking ──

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
      canvas.setPointerCapture(p.pointerId);
      canvas.style.cursor = 'grabbing';
    });
    this.listen(canvas, 'pointermove', e => {
      const p = e as PointerEvent;
      if (!from || p.pointerId !== from.id) return;
      const dx = p.clientX - from.x;
      const dy = p.clientY - from.y;
      if (!from.moved && Math.hypot(dx, dy) < 5) return; // a tap that shook
      from.moved = true;
      from.x = p.clientX;
      from.y = p.clientY;
      this.turn -= dx * 0.006;
      this.tilt = Math.min(TILT.max, Math.max(TILT.min, this.tilt + dy * 0.005));
      this.ask();
    });
    const end = (e: Event) => {
      const p = e as PointerEvent;
      if (!from || p.pointerId !== from.id) return;
      const tapped = !from.moved && e.type === 'pointerup';
      from = null;
      canvas.style.cursor = 'grab';
      if (tapped) this.on.select(this.at(p.clientX, p.clientY));
    };
    this.listen(canvas, 'pointerup', end);
    this.listen(canvas, 'pointercancel', end);
  }

  // The module at this place on the screen: the one under it, else the one whose name is, else the nearest
  // within a fingertip
  private at(x: number, y: number): string | null {
    const rect = this.renderer.domElement.getBoundingClientRect();
    const place = new Vector2(((x - rect.left) / rect.width) * 2 - 1, 1 - ((y - rect.top) / rect.height) * 2);
    const ray = new Raycaster();
    ray.setFromCamera(place, this.camera);
    const hit = ray.intersectObjects([...this.nodes.values()].map(n => n.mesh))[0];
    if (hit) return hit.object.userData.id as string;
    // A hidden name has no size. Where two names cross, the one on top counts
    const [named] = [...this.nodes].filter(([, { label }]) => {
      const name = label.getBoundingClientRect();
      return name.width > 0 && x >= name.left && x <= name.left + name.width && y >= name.top && y <= name.top + name.height;
    }).sort(([, a], [, b]) => Number(b.label.style.zIndex) - Number(a.label.style.zIndex));
    if (named) return named[0];
    let best: { id: string; far: number } | null = null;
    for (const [id, node] of this.nodes) {
      const spot = node.at.clone().project(this.camera);
      const far = Math.hypot((spot.x - place.x) * rect.width, (spot.y - place.y) * rect.height) / 2;
      if (far < 32 && (!best || far < best.far)) best = { id, far };
    }
    return best?.id ?? null;
  }

  // ── Drawing ──

  private resize(): void {
    const { clientWidth: width, clientHeight: height } = this.box;
    if (!width || !height) return;
    this.renderer.setSize(width, height, false);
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
    this.drawnAt = now;
    for (const trip of [...this.trips]) {
      const along = (now - trip.startsAt) / TRIP_MS;
      if (along >= 1) this.removeTrip(trip);
      else if (along >= 0) {
        trip.ball.visible = true;
        trip.ball.position.copy(trip.line.curve.getPoint(along * along * (3 - 2 * along)));
      }
    }
    const { clientWidth: width, clientHeight: height } = this.box;
    if (!width || !height) return;
    placeCamera(this.camera, width / height, this.turn, this.tilt);
    this.renderer.render(this.scene, this.camera);
    for (const node of this.nodes.values()) {
      const below = node.at.clone();
      below.y -= node.size + 0.12;
      const spot = below.project(this.camera);
      node.label.style.transform = `translate(-50%, 0) translate(${((spot.x + 1) / 2) * width}px, ${((1 - spot.y) / 2) * height}px)`;
      node.line.style.display = width < NARROW ? 'none' : '';
      node.label.style.display = width < TINY ? 'none' : '';
      node.label.style.zIndex = String(Math.round((1 - spot.z) * 10_000)); // the nearer one on top
    }
    if (this.trips.length) this.ask();
  };
}
