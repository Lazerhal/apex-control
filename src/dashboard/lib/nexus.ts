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
  last_at: string | null;
};

export type NexusLink = {
  sender: string;
  receiver: string;
  count: number;
  errors: number;
  last_at: string;
  last_what: string;
};

// One event. Without a sender it is the receiver's own work, or doesn't say who asked
export type NexusTrip = { seq: number; at: string; sender: string | null; receiver: string; what: string; ok: boolean };

export type NexusMap = {
  hours: number;
  seq: number;
  pace: { level: 'full' | 'still' | 'off'; why: string };
  modules: NexusModule[];
  links: NexusLink[];
  recent: NexusTrip[]; // newest first
};

export const STATES: Record<NexusState, { label: string; color: string }> = {
  trouble: { label: 'Needs a look', color: '#EF4444' },
  paused: { label: 'Paused', color: '#F59E0B' },
  working: { label: 'Working', color: '#3B82F6' },
  fine: { label: 'Fine', color: '#10B981' },
  quiet: { label: 'Quiet', color: '#9CA3AF' },
};

// ── Where the modules stand ───────────────────────────────────────

export type Spot = [x: number, y: number, z: number];

// Height says what a module is for: above, how you steer; in the middle, Core and what works around
// it; below, what watches the sites and runs the PC. Around their ring the places look uneven on
// purpose: from where the map starts, no module covers another or its name, on a phone either
// (tests/nexus.test.mjs)
export const SPOTS: Record<string, Spot> = {
  austin: [-4.5, 3.6, 1.4],
  nexus: [1.2, 3.6, -2.8],
  core: [0, 0, 0],
  ideas: [-6.4, 0.2, 2.8],
  forge: [-4.9, 0.2, 0.1],
  scribe: [-3.4, 0.2, -3.9],
  oracle: [3.2, 0.2, -5.5],
  ledger: [6.4, 0.2, -2.1],
  scout: [5.5, 0.2, 4.3],
  ventures: [2.6, 0.2, 3.7],
  sentinel: [-4.9, -3.4, 0.6],
  hermes: [-1.9, -3.4, 2.5],
  morpheus: [2.9, -3.4, 1.9],
};

// A module the page doesn't know yet still gets a place: on a wider ring, so it covers no other
export function spotOf(id: string, index: number): Spot {
  if (Object.hasOwn(SPOTS, id)) return SPOTS[id];
  const angle = index * 2.4; // the golden angle: neighbors never line up
  return [Math.cos(angle) * 8, 0.2, Math.sin(angle) * 8];
}

// ── What is new ───────────────────────────────────────────────────

// The trips in this answer that weren't in the last one and have both ends, oldest first
export function newTrips(seen: ReadonlySet<number> | null, map: NexusMap): NexusTrip[] {
  if (!seen) return []; // the first answer: all of it happened before you looked
  return map.recent.filter(t => t.sender !== null && !seen.has(t.seq)).reverse();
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
): Drawing {
  const off = (note: string, offer: Drawing['offer']): Drawing => ({ show: false, moving: false, note, offer });
  if (device.problem) return off(device.problem, null);
  if (pace.level === 'off' && !allowed.busy) return off(`3D is off: ${pace.why}.`, 'busy');
  if (device.lessMotion && !allowed.motion) return off('3D is off because this device asks for less motion.', 'motion');
  if (pace.level !== 'full') return { show: true, moving: false, note: `Nothing travels for now: ${pace.why}.`, offer: null };
  if (device.lessMotion) return { show: true, moving: false, note: 'Nothing travels, because this device asks for less motion.', offer: null };
  return { show: true, moving: true, note: '', offer: null };
}

// ── The list ──────────────────────────────────────────────────────

// A module's links in words: ['From Core: 12, 1 with an error', 'To Hermes: 3']
export function linkWords(id: string, map: NexusMap): string[] {
  const name = (other: string) => map.modules.find(m => m.id === other)?.name ?? other;
  const count = (l: NexusLink) =>
    `${l.count}${l.errors ? `, ${l.errors} with an error` : ''}`;
  return [
    ...map.links.filter(l => l.receiver === id).map(l => `From ${name(l.sender)}: ${count(l)}`),
    ...map.links.filter(l => l.sender === id).map(l => `To ${name(l.receiver)}: ${count(l)}`),
  ];
}

// The line above the map: how many need a look, and what travelled
export function headline(map: NexusMap): string {
  const bad = map.modules.filter(m => m.state === 'trouble');
  const trips = map.links.reduce((sum, l) => sum + l.count, 0);
  const first = bad.length === 0 ? 'No module needs a look.'
    : bad.length === 1 ? `${bad[0].name} needs a look.`
    : `${bad.length} modules need a look: ${bad.map(m => m.name).join(', ')}.`;
  const second = trips === 0 ? `Nothing passed between modules in the last ${map.hours} hours.`
    : `${trips} ${trips === 1 ? 'event' : 'events'} passed between modules in the last ${map.hours} hours.`;
  return `${first} ${second}`;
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
