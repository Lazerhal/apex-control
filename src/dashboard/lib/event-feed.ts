// Live activity feed logic, kept free of React so it can be tested on its own.

export type ApexEvent = {
  id: string;
  seq: number;
  created_at: string;
  kind: string;
  source: string;
  project_id: string | null;
  [key: string]: unknown;
};

export const INITIAL_EVENTS = 20;
// The feed never grows past this many rows
export const MAX_EVENTS = 100;
export const RETRY_MIN_MS = 1000;
export const RETRY_MAX_MS = 30000;

export type FeedStatus = 'connecting' | 'live' | 'reconnecting';

// Newest first, unique by id, capped. Either list may overlap the other. By seq, the order the
// events were written in: the server's clock can step backwards, so created_at cannot tell.
export function mergeEvents(current: ApexEvent[], incoming: ApexEvent[], max = MAX_EVENTS): ApexEvent[] {
  const byId = new Map<string, ApexEvent>();
  for (const e of [...current, ...incoming]) byId.set(e.id, e);
  return [...byId.values()]
    .sort((a, b) => b.seq - a.seq)
    .slice(0, max);
}

export function parseEvent(raw: string): ApexEvent | null {
  try {
    const data = JSON.parse(raw);
    if (
      data && typeof data.id === 'string' && typeof data.seq === 'number' &&
      typeof data.created_at === 'string'
    ) return data as ApexEvent;
  } catch {
    // a malformed message is ignored
  }
  return null;
}

export function projectName(projectId: string | null, names: Record<string, string>): string {
  if (!projectId) return '—';
  return names[projectId] ?? 'Unknown project';
}

// A time of day, with the short month and day when the event is not from today
export function formatTime(iso: string, now: number = Date.now()): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '—';
  const time = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  if (d.toDateString() === new Date(now).toDateString()) return time;
  return `${d.toLocaleDateString([], { month: 'short', day: 'numeric' })} ${time}`;
}

export type EventSourceLike = {
  onopen: ((ev: Event) => void) | null;
  onmessage: ((ev: MessageEvent) => void) | null;
  onerror: ((ev: Event) => void) | null;
  close(): void;
};

export type FeedDeps = {
  fetchEvents: (limit: number) => Promise<ApexEvent[]>;
  createSource: () => EventSourceLike;
  onEvents: (update: (current: ApexEvent[]) => ApexEvent[]) => void;
  onStatus: (status: FeedStatus) => void;
  setTimer?: (fn: () => void, ms: number) => unknown;
  clearTimer?: (handle: unknown) => void;
};

// Opens the stream, loads the latest events, and starts over with a growing delay whenever either fails.
// Returns a function that stops everything.
export function startFeed(deps: FeedDeps): () => void {
  const setTimer = deps.setTimer ?? ((fn, ms) => setTimeout(fn, ms));
  const clearTimer = deps.clearTimer ?? ((h) => clearTimeout(h as ReturnType<typeof setTimeout>));
  let stopped = false;
  let source: EventSourceLike | null = null;
  let timer: unknown = null;
  let delay = RETRY_MIN_MS;
  let attempt = 0;

  const closeSource = () => {
    if (source) {
      source.onopen = source.onmessage = source.onerror = null;
      source.close();
      source = null;
    }
  };

  const fail = () => {
    if (stopped || timer !== null) return;
    // Anything still pending from the attempt that failed must not touch the feed or the delay
    attempt++;
    closeSource();
    deps.onStatus('reconnecting');
    timer = setTimer(() => {
      timer = null;
      connect();
    }, delay);
    delay = Math.min(delay * 2, RETRY_MAX_MS);
  };

  const connect = () => {
    if (stopped) return;
    const mine = ++attempt;
    const live = () => !stopped && mine === attempt;
    // The server starts listening before it answers the stream request, so loading the history
    // once the stream is open leaves no gap: an event is either in the history or on the stream.
    // Duplicates merge away by id.
    try {
      source = deps.createSource();
    } catch {
      fail();
      return;
    }
    const opened = source;
    opened.onopen = () => {
      if (!live()) return;
      deps.onStatus('live');
      deps
        .fetchEvents(INITIAL_EVENTS)
        .then((events) => {
          if (!live()) return;
          // Both the stream and the history worked for this attempt, so the backoff starts over
          delay = RETRY_MIN_MS;
          deps.onEvents((cur) => mergeEvents(cur, events));
        })
        .catch(() => {
          if (live()) fail();
        });
    };
    opened.onmessage = (ev) => {
      if (!live()) return;
      const event = parseEvent(ev.data);
      if (event) deps.onEvents((cur) => mergeEvents(cur, [event]));
    };
    opened.onerror = () => {
      if (live()) fail();
    };
  };

  deps.onStatus('connecting');
  connect();

  return () => {
    stopped = true;
    if (timer !== null) clearTimer(timer);
    closeSource();
  };
}
