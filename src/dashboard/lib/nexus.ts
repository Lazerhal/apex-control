// The Nexus map's data (GET /api/nexus, src/nexus.py) and everything about the page that needs no
// browser: where each module stands, what is new, whether 3D may run, and the live updates.
// Tested in tests/nexus.test.mjs. The drawing itself is lib/nexus-scene.ts.
import { startFeed, type ApexEvent, type EventSourceLike, type FeedStatus } from './event-feed';

export type NexusState = 'trouble' | 'paused' | 'working' | 'fine' | 'quiet';

export type NexusModule = {
  id: string;
  name: string;
  about: string;
  state: NexusState;
  words: string;
  events: number;
  waiting: number; // its own requests that wait for your OK and name no project
  last_at: string | null;
};

export type NexusProject = {
  id: string; // project:EXS
  key: string;
  name: string;
  color: number; // which of PROJECT_COLORS
  state: 'waiting' | 'working' | 'fine' | 'quiet';
  words: string;
  events: number;
  waiting: number;
  last_at: string | null;
};

// Between two modules, or from a module to a project
export type NexusLink = {
  sender: string;
  receiver: string;
  count: number;
  errors: number;
  last_at: string | null; // null: it only runs now, and has no events yet
  last_what: string;
  lately: Record<string, number>; // the events of the last 15 minutes by project ('' without one)
  running: boolean;
};

// One event. Without a sender it is the receiver's own work, or doesn't say who asked. With a project it
// goes on from the receiver to that
export type NexusTrip = { seq: number; at: string; sender: string | null; receiver: string; project: string | null; what: string; ok: boolean };

export type NexusWaiting = { key: string; node: string; since: string };

export type NexusNumbers = {
  waiting: number; building: number; queued: number; jobs: number; hour: number; day: number; errors: number;
  gpu_pct: number | null; gpu_c: number | null; cpu_pct: number | null; memory_pct: number | null;
};

export type NexusMap = {
  hours: number;
  seq: number;
  pace: { level: 'full' | 'still' | 'off'; why: string };
  modules: NexusModule[];
  projects: NexusProject[];
  projects_left_out: number;
  waiting: NexusWaiting[]; // the oldest ones: numbers.waiting counts them all
  numbers: NexusNumbers;
  links: NexusLink[];
  recent: NexusTrip[]; // newest first
};

export const STATES: Record<NexusState, { label: string; color: string }> = {
  trouble: { label: 'Needs a look', color: '#EF4444' },
  paused: { label: 'Paused', color: '#CBD5E1' },
  working: { label: 'Working', color: '#3B82F6' },
  fine: { label: 'Fine', color: '#10B981' },
  quiet: { label: 'Quiet', color: '#9CA3AF' },
};

// Orange says one thing on this page: it waits for your OK
export const WAITING_COLOR = '#FF8A1F';

// The projects' colors, as many as the map shows (PROJECTS in src/nexus.py). None is near orange or red
export const PROJECT_COLORS = [
  '#4EA8FF', '#3DDC97', '#B57BFF', '#FF7AC6', '#35D6E6', '#C6E84E', '#7C8CFF', '#F3E36B', '#E58CFF', '#8FE3C8', '#A9C9E8', '#D8B4C8',
];
export const projectColor = (color: number): string => PROJECT_COLORS[color % PROJECT_COLORS.length];

// ── Where the modules stand ───────────────────────────────────────

export type Spot = [x: number, y: number, z: number];

// Height says what a module is for: above, how you steer; in the middle, Core and what works around
// it; below, what watches the sites and runs the PC. Around their ring the places look uneven on
// purpose: from where the map starts, no module covers another or its name, on a phone either
// (tests/nexus.test.mjs)
export const SPOTS: Record<string, Spot> = {
  core: [0, 0, 0],
  austin: [-2.6, 4.9, -4.9],
  nexus: [2.9, 4.9, -4.5],
  ideas: [-3.6, -0.6, -0.1],
  forge: [-6, 1.3, -1.5],
  scribe: [3.3, 0.3, 4.6],
  oracle: [5.7, 1.3, -2.3],
  ledger: [-5.4, -0.6, 2.7],
  scout: [-1.2, 0.2, 5.9],
  ventures: [2.4, -0.6, -2.7],
  sentinel: [3.8, -4.9, 0.5],
  hermes: [3.7, -4.9, 4.2],
  morpheus: [-0.7, -4.9, 5.6],
};

// A module the page doesn't know yet still gets a place: on a wider ring, so it covers no other
export function spotOf(id: string, index: number): Spot {
  if (Object.hasOwn(SPOTS, id)) return SPOTS[id];
  const angle = index * 2.4; // the golden angle: neighbors never line up
  return [Math.cos(angle) * 6.4, 0.2, Math.sin(angle) * 6.4];
}

// Projects go round the modules, evenly, one a little higher and the next a little lower
export function projectSpot(index: number, count: number): Spot {
  const angle = 4.88 + (index / Math.max(1, count)) * Math.PI * 2;
  return [Math.sin(angle) * 8, index % 2 ? -0.9 : 1.1, Math.cos(angle) * 8];
}

// ── What is new ───────────────────────────────────────────────────

// The trips in this answer that weren't in the last one and go somewhere, oldest first
export function newTrips(seen: ReadonlySet<number> | null, map: NexusMap): NexusTrip[] {
  if (!seen) return []; // the first answer: all of it happened before you looked
  return map.recent.filter(t => (t.sender !== null || t.project !== null) && !seen.has(t.seq)).reverse();
}

// ── Whether 3D may run ────────────────────────────────────────────

export type Drawing = {
  show: boolean; // the 3D map, above the list
  moving: boolean; // trips travel; otherwise their link lights up
  note: string; // why it isn't shown, or stands still
  offer: 'busy' | 'motion' | null; // what "Show 3D anyway" would set aside
};

export function drawing(
  pace: NexusMap['pace'],
  device: { lessMotion: boolean; problem: string | null },
  allowed: { busy: boolean; motion: boolean },
  stopped = false, // with the page's own button
): Drawing {
  const off = (note: string, offer: Drawing['offer']): Drawing => ({ show: false, moving: false, note, offer });
  if (device.problem) return off(device.problem, null);
  if (pace.level === 'off' && !allowed.busy) return off(`3D is off: ${pace.why}.`, 'busy');
  if (device.lessMotion && !allowed.motion) return off('3D is off because this device asks for less motion.', 'motion');
  if (pace.level !== 'full') return { show: true, moving: false, note: `Nothing travels for now: ${pace.why}.`, offer: null };
  if (device.lessMotion) return { show: true, moving: false, note: 'Nothing travels, because this device asks for less motion.', offer: null };
  if (stopped) return { show: true, moving: false, note: 'It stands still, because you stopped it here.', offer: null };
  return { show: true, moving: true, note: '', offer: null };
}

// Leaves only this part of the page to the keyboard and to screen readers, for while it covers the rest.
// Returns what gives the rest back
export function onlyThis(part: HTMLElement): () => void {
  const off: HTMLElement[] = [];
  // Not what stands in the body itself: Next.js keeps its own things there
  for (let at = part; at.parentElement && at.parentElement !== part.ownerDocument.body; at = at.parentElement) {
    for (const other of at.parentElement.children as HTMLCollectionOf<HTMLElement>) {
      if (other === at || other.inert) continue;
      other.inert = true;
      off.push(other);
    }
  }
  return () => off.forEach(other => { other.inert = false; });
}

// Asks the browser for the whole screen. It answers a moment later: if the map no longer covers the page by
// then, the browser leaves it again. Without an answer (an iPhone, a refusal) the map still fills the window
export async function wholeScreen(page: Pick<Document, 'exitFullscreen'> & { documentElement: Pick<Element, 'requestFullscreen'> },
  covering: () => boolean): Promise<void> {
  try {
    await page.documentElement.requestFullscreen();
    if (!covering()) await page.exitFullscreen();
  } catch { /* the page works without it */ }
}

// ── The list ──────────────────────────────────────────────────────

export const isProject = (id: string): boolean => id.startsWith('project:');
// The graphics card's two sensors come one by one, so one can be missing
export const reading = (pct: number | null, celsius: number | null = null): string =>
  [pct === null ? '' : `${Math.round(pct)}%`, celsius === null ? '' : `${Math.round(celsius)} °C`].filter(Boolean).join(', ') || 'No reading';

export const nameOf = (id: string, map: NexusMap): string => [...map.modules, ...map.projects].find(m => m.id === id)?.name ?? id;

// The links of a module or project in words: ['From Core: 12, 1 with an error', 'To Hermes: 3']
export function linkWords(id: string, map: NexusMap): string[] {
  const name = (other: string) => nameOf(other, map);
  const count = (l: NexusLink) =>
    [l.count ? `${l.count}` : '', l.errors ? `${l.errors} with an error` : '', l.running ? 'running now' : ''].filter(Boolean).join(', ');
  return [
    ...map.links.filter(l => l.receiver === id).map(l => `From ${name(l.sender)}: ${count(l)}`),
    ...map.links.filter(l => l.sender === id).map(l => `To ${name(l.receiver)}: ${count(l)}`),
  ];
}

// The line above the map: what needs a look, what waits for you, and what travelled
export function headline(map: NexusMap): string {
  const bad = map.modules.filter(m => m.state === 'trouble');
  const waiting = map.numbers.waiting;
  const ask = waiting === 0 ? '' : ` ${waiting} ${waiting === 1 ? 'request waits' : 'requests wait'} for your OK.`;
  const trips = map.links.filter(l => !isProject(l.receiver)).reduce((sum, l) => sum + l.count, 0);
  const first = bad.length === 0 ? 'No module needs a look.'
    : bad.length === 1 ? `${bad[0].name} needs a look.`
    : `${bad.length} modules need a look: ${bad.map(m => m.name).join(', ')}.`;
  const second = trips === 0 ? `Nothing passed between modules in the last ${map.hours} hours.`
    : `${trips} ${trips === 1 ? 'event' : 'events'} passed between modules in the last ${map.hours} hours.`;
  return `${first}${ask} ${second}`;
}

// ── Live updates ──────────────────────────────────────────────────

export const POLL_MS = 60_000; // states change without an event too: a job, a reading, a hold
export const LOAD_MS = 15_000; // an answer later than this isn't waited for: the next one would wait behind it
export const RING_MS = 500; // events that come together are fetched together

export type LiveDeps = {
  load: () => Promise<NexusMap>;
  createSource: () => EventSourceLike;
  onMap: (map: NexusMap, trips: NexusTrip[]) => void;
  onStatus: (status: FeedStatus | 'paused') => void;
  onError: (error: unknown) => void;
  isHidden: () => boolean;
  onVisibility: (changed: () => void) => () => void;
  setTimer?: (fn: () => void, ms: number) => unknown;
  clearTimer?: (handle: unknown) => void;
  now?: () => number;
};

// Keeps the map current while the tab is looked at. The event stream is only the doorbell: each event
// asks for the map again. While the tab is hidden nothing runs, the stream included, and what happened
// meanwhile is in the counts but never travels late. Returns a function that stops everything.
export function startLive(deps: LiveDeps): () => void {
  const setTimer = deps.setTimer ?? ((fn, ms) => setTimeout(fn, ms));
  const clearTimer = deps.clearTimer ?? ((h) => clearTimeout(h as ReturnType<typeof setTimeout>));
  let stopFeed: (() => void) | null = null;
  let ring: unknown = null;
  let poll: unknown = null;
  const now = deps.now ?? Date.now;
  let seen: Set<number> | null = null;
  let answeredAt = 0;
  // Moves on each start and stop: an answer that comes after it is dropped
  let round = 0;
  let loading: Promise<void> | null = null;
  let again = false;

  const refreshQuietly = () => {
    refresh().catch(() => {}); // already said
  };
  // Asks for the map in a moment. Every request but the first two of a start comes through here, so they
  // are RING_MS apart at least, however fast or slow the answers are
  const knock = () => {
    ring ??= setTimer(() => {
      ring = null;
      refreshQuietly();
    }, RING_MS);
  };

  // One request at a time. Asked for while one runs, another follows it: that one may have been
  // answered before the event was written
  const refresh = (): Promise<void> => {
    if (loading) {
      again = true;
      return loading;
    }
    const mine = round;
    const run = async () => {
      const map = await deps.load();
      if (mine !== round) return;
      // No answer for a while, as when the PC slept or APEX was down: what came meanwhile isn't live
      if (now() - answeredAt > 2 * POLL_MS) seen = null;
      answeredAt = now();
      const trips = newTrips(seen, map);
      seen = new Set(map.recent.map(t => t.seq));
      deps.onMap(map, trips);
    };
    const current: Promise<void> = run().catch(e => {
      // Said here, whoever asked. The stream opens again after a failure
      if (mine === round) deps.onError(e);
      throw e;
    }).finally(() => {
      if (mine !== round) return;
      loading = null;
      if (again) knock();
      again = false;
    });
    loading = current;
    return current;
  };

  const nextPoll = () => {
    poll = setTimer(() => {
      knock();
      nextPoll();
    }, POLL_MS);
  };

  const start = () => {
    round++;
    loading = null;
    again = false;
    seen = null;
    refreshQuietly(); // not only once the stream opens: the map shows without it too
    stopFeed = startFeed({
      // The stream is open: what was written before it opened is fetched once more
      fetchEvents: async () => {
        await refresh();
        return [];
      },
      createSource: deps.createSource,
      onEvents: (update: (current: ApexEvent[]) => ApexEvent[]) => {
        if (update([]).length > 0) knock();
      },
      onStatus: deps.onStatus,
      setTimer: deps.setTimer,
      clearTimer: deps.clearTimer,
    });
    nextPoll();
  };

  const stop = () => {
    round++;
    stopFeed?.();
    stopFeed = null;
    for (const timer of [ring, poll]) if (timer !== null) clearTimer(timer);
    ring = poll = null;
  };

  const look = () => {
    if (deps.isHidden()) {
      if (!stopFeed) return;
      stop();
      deps.onStatus('paused');
    } else if (!stopFeed) start();
  };
  const unwatch = deps.onVisibility(look);
  look();
  return () => {
    unwatch();
    stop();
  };
}
