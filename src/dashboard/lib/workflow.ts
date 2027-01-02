// The Workflow page's data (GET /api/workflow, src/workflow.py) and everything about the page that needs no
// browser: the words, what moved since the last look, and when it looks again. Tested in
// tests/workflow.test.mjs.
import { startFeed, type ApexEvent, type EventSourceLike, type FeedStatus } from './event-feed';
import { safePrUrl } from './forge';

export type JobState = 'approval' | 'trouble' | 'moving' | 'waiting' | 'yours' | 'live' | 'merged';

export type Job = {
  id: string;
  ref: string;
  title: string;
  kind: 'idea' | 'request';
  project: string | null;
  stage: string;
  state: JobState;
  now: string;
  next: string | null;
  request: string | null;
  url: string | null;
  changed_at: string | null;
};

export type Board = {
  days: number;
  cut: boolean; // too many change requests: some are left out
  paused: boolean;
  rest: string | null; // why the page should do as little as it can
  backlog: number;
  other_approvals: number;
  stages: { id: string; name: string; about: string }[];
  jobs: Job[];
};

// ── The words ─────────────────────────────────────────────────────

const count = (jobs: Job[], ...states: JobState[]) => jobs.filter(j => states.includes(j.state)).length;
const s = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

// The line above the stages: what waits for him, then what is worked on
export function headline({ jobs, other_approvals }: Board): string {
  if (jobs.length === 0) return 'Nothing is on its way. Start with an idea, or give Forge something to build.';
  const wait = count(jobs, 'approval');
  const wrong = count(jobs, 'trouble');
  const yours = count(jobs, 'yours');
  const moving = count(jobs, 'moving');
  return [
    wait === 0 ? `${other_approvals ? 'No job' : 'Nothing'} waits for your OK.` : `${s(wait, 'job waits', 'jobs wait')} for your OK.`,
    wrong > 0 && `${s(wrong, 'needs', 'need')} a look.`,
    yours > 0 && `${s(yours, 'is', 'are')} yours to take further.`,
    moving === 0 ? 'Nothing is being worked on now.' : `${s(moving, 'is', 'are')} being worked on now.`,
  ].filter(Boolean).join(' ');
}

export type Action = { label: string; href: string; outside: boolean };

// The approval requests that belong to no job here, or null
export function others({ jobs, other_approvals: n }: Board): string | null {
  const too = count(jobs, 'approval') > 0 ? ' too' : '';
  if (n === 0) return null;
  return n === 1 ? `1 approval that is for no job here waits${too}` : `${n} approvals that are for no job here wait${too}`;
}

// Where a job is decided on or looked at. He approves there, and not on this page: an approval is for the
// whole text of its request, which a card has no room for
export function action(job: Job): Action {
  const pr = safePrUrl(job.url);
  if (job.request) return { label: `Read and decide ${job.request}`, href: '/dashboard/approvals', outside: false };
  if (pr) return { label: 'Open the pull request', href: pr, outside: true };
  if (job.kind === 'idea') {
    return { label: job.state === 'approval' ? 'Read the spec' : 'Open Ideas', href: '/dashboard/ideas', outside: false };
  }
  return { label: 'Open Forge', href: '/dashboard/forge', outside: false };
}

const SHOWN = 6;

// The cards of a stage until he asks for all: the first few, each one that waits for his OK or needs a look, and
// the one the keyboard is on
export function visible(jobs: Job[], focused: string | undefined): Job[] {
  return jobs.filter((job, n) => n < SHOWN || job.state === 'approval' || job.state === 'trouble' || job.id === focused);
}

// ── What moved ────────────────────────────────────────────────────

export type Move = { id: string; ref: string; from: string | null; to: string }; // from: null for a new job

// The jobs that are in another stage than in the board before, or are new. Nothing for the first board: all
// of it happened before he looked
export function moves(before: Board | null, after: Board): Move[] {
  if (!before) return [];
  const was = new Map(before.jobs.map(j => [j.id, j.stage]));
  return after.jobs.filter(j => was.get(j.id) !== j.stage)
    .map(j => ({ id: j.id, ref: j.ref, from: was.get(j.id) ?? null, to: j.stage }));
}

export function moveWords(move: Move, stages: Board['stages']): string {
  const name = (id: string) => stages.find(stage => stage.id === id)?.name ?? id;
  return move.from === null ? `${move.ref} is new in ${name(move.to)}.`
    : `${move.ref} went from ${name(move.from)} to ${name(move.to)}.`;
}

// ── When it looks again ───────────────────────────────────────────

export const POLL_MS = 60_000; // some things change without an event: a hold, a read of GitHub's checks
export const RETRY_MS = 10_000; // after a look that failed
export const LOAD_MS = 15_000; // an answer later than this isn't waited for
export const RING_MS = 500; // events that come together are one look

// The events that can change a job. The others (a sensor, a scheduled job) ask for nothing
const ABOUT = /^(idea|change_request|forge|approval|project|control|gpu)\./;

export type WatchStatus = FeedStatus | 'resting' | 'hidden';

export type WatchDeps = {
  load: () => Promise<Board>;
  createSource: () => EventSourceLike;
  onBoard: (board: Board) => void;
  onStatus: (status: WatchStatus) => void;
  onError: (error: unknown) => void;
  isHidden: () => boolean;
  onVisibility: (changed: () => void) => () => void;
  setTimer?: (fn: () => void, ms: number) => unknown;
  clearTimer?: (handle: unknown) => void;
};

// Keeps the board current while the tab is looked at. The event stream is only the doorbell: an event about
// a job asks for the whole board again. While he is gaming (board.rest) the stream is closed and the page
// looks once a minute; while the tab is hidden nothing runs. Returns a function that stops everything.
export function startWatch(deps: WatchDeps): () => void {
  const setTimer = deps.setTimer ?? ((fn, ms) => setTimeout(fn, ms));
  const clearTimer = deps.clearTimer ?? (h => clearTimeout(h as ReturnType<typeof setTimeout>));
  let stopFeed: (() => void) | null = null;
  let bell: unknown = null;
  let poll: unknown = null;
  let loading = false;
  let again = false;
  let resting = false;
  let round = 0; // moves when it starts or stops: an answer from before is dropped
  let on = false;

  const silence = () => {
    stopFeed?.();
    stopFeed = null;
    if (bell !== null) clearTimer(bell);
    bell = null;
  };

  const ring = () => {
    bell ??= setTimer(() => {
      bell = null;
      look();
    }, RING_MS);
  };

  const listen = () => {
    stopFeed ??= startFeed({
      // The stream is open: what was written since the last look is looked up once
      fetchEvents: async () => {
        ring();
        return [];
      },
      createSource: deps.createSource,
      onEvents: (update: (current: ApexEvent[]) => ApexEvent[]) => {
        if (update([]).some(e => ABOUT.test(e.kind))) ring();
      },
      onStatus: deps.onStatus,
      setTimer: deps.setTimer,
      clearTimer: deps.clearTimer,
    });
  };

  const look = async () => {
    if (loading) { // that answer may be from before the event
      again = true;
      return;
    }
    const mine = round;
    loading = true;
    if (poll !== null) clearTimer(poll);
    poll = null;
    let next = POLL_MS;
    try {
      const board = await deps.load();
      if (mine !== round) return;
      resting = board.rest !== null;
      if (!resting) listen();
      else {
        silence();
        deps.onStatus('resting');
      }
      deps.onBoard(board);
    } catch (e) {
      if (mine !== round) return;
      if (!resting) next = RETRY_MS;
      deps.onError(e);
    }
    loading = false;
    if (again && stopFeed) ring();
    again = false;
    poll = setTimer(look, next);
  };

  const stop = () => {
    on = loading = again = false;
    round++;
    silence();
    if (poll !== null) clearTimer(poll);
    poll = null;
  };

  const visibility = () => {
    if (deps.isHidden()) {
      if (on) stop();
      deps.onStatus('hidden');
    } else if (!on) {
      on = true;
      deps.onStatus('connecting');
      look();
    }
  };
  const unwatch = deps.onVisibility(visibility);
  visibility();
  return () => {
    unwatch();
    stop();
  };
}
