'use client';
import Link from 'next/link';
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react';
import NexusView from '@/components/nexus-view';
import NexusWall, { WALL_EDGE } from '@/components/nexus-wall';
import { apiFetch } from '@/lib/api';
import {
  drawing, headline, linkWords, LOAD_MS, onlyThis, projectColor, STATES, startLive, WAITING_COLOR, wholeScreen, type NexusMap, type NexusTrip,
} from '@/lib/nexus';
import { ago } from '@/lib/reports';

const watch = (query: string) => (changed: () => void) => {
  const list = window.matchMedia(query);
  list.addEventListener('change', changed);
  return () => list.removeEventListener('change', changed);
};
const LESS_MOTION = '(prefers-reduced-motion: reduce)';
const WIDE = '(min-width: 1000px)'; // room for the numbers at the sides of a full screen
const watchMotion = watch(LESS_MOTION);
const watchWide = watch(WIDE);
const watchSize = (changed: () => void) => {
  window.addEventListener('resize', changed);
  return () => window.removeEventListener('resize', changed);
};
const never = () => () => {};

// Kept on this device. Without storage it is only forgotten
const STOPPED = 'apex.map.stopped';
function wasStopped(): boolean {
  try {
    return localStorage.getItem(STOPPED) === '1';
  } catch {
    return false;
  }
}
function keepStopped(stopped: boolean) {
  try {
    localStorage.setItem(STOPPED, stopped ? '1' : '0');
  } catch {
    // private browsing
  }
}

const LIVE = {
  connecting: { text: 'Connecting', color: '#F59E0B' },
  live: { text: 'Live', color: '#10B981' },
  reconnecting: { text: 'Reconnecting', color: '#F59E0B' },
  paused: { text: 'Paused', color: '#6B7280' },
} as const;

const button = {
  minHeight: '44px', padding: '0 16px', borderRadius: '8px', border: '1px solid var(--border-bright)',
  background: 'transparent', color: 'var(--text-primary)', fontSize: '13px', cursor: 'pointer',
} as const;
const card = { background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '12px', overflow: 'hidden', marginBottom: '20px' } as const;
const quiet = { display: 'block', fontSize: '12px', color: 'var(--text-secondary)' } as const;

// A module or a project, in the list and under the full-screen map
type Row = { id: string; name: string; about: string; label: string; color: string; words: string; waiting: number; last_at: string | null };
const PROJECT_LABEL = { waiting: 'Waits for you', working: 'Working', fine: 'Fine', quiet: 'Quiet' };
const moduleRows = (map: NexusMap): Row[] => map.modules.map(m => ({ ...m, ...(STATES[m.state] ?? STATES.quiet) }));
// A project's words already say what waits
const projectRows = (map: NexusMap): Row[] => map.projects.map(p => ({ ...p, waiting: 0, about: p.key, label: PROJECT_LABEL[p.state] ?? 'Quiet', color: projectColor(p.color) }));

function List({ title, rows, map, loadedAt, selected, onSelect }: {
  title: string; rows: Row[]; map: NexusMap; loadedAt: number; selected: string | null; onSelect: (id: string) => void;
}) {
  return (
    <section aria-label={title} style={card}>
      <h2 style={{ fontSize: '14px', fontWeight: 600, margin: 0, padding: '14px 18px' }}>{title}</h2>
      <ul style={{ listStyle: 'none', margin: 0, padding: 0 }}>
        {rows.map(row => {
          const links = linkWords(row.id, map);
          return (
            <li key={row.id} style={{ borderTop: '1px solid var(--border)', background: selected === row.id ? 'var(--bg-elevated)' : 'transparent' }}>
              <button onClick={() => onSelect(row.id)} aria-pressed={selected === row.id} style={{
                width: '100%', minHeight: '44px', padding: '12px 18px', border: 'none', background: 'none', color: 'inherit', textAlign: 'left',
                cursor: 'pointer', display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(210px, 100%), 1fr))', gap: '4px 20px', fontSize: '13px', lineHeight: 1.5,
              }}>
                <span>
                  <b style={{ fontWeight: 600 }}>{row.name}</b>
                  <span style={quiet}>{row.about}</span>
                </span>
                <span>
                  <span style={{ color: row.color, fontWeight: 600 }}>{row.label}</span>
                  <span style={quiet}>{row.words}</span>
                  {row.waiting > 0 && <span style={{ ...quiet, color: WAITING_COLOR }}>{row.waiting} {row.waiting === 1 ? 'waits' : 'wait'} for your OK</span>}
                  {row.last_at && <span style={quiet}>Last active {ago(row.last_at, loadedAt)}</span>}
                </span>
                <span style={{ fontSize: '12px', color: 'var(--text-secondary)' }}>
                  {links.length === 0 ? 'No traffic' : links.map(line => <span key={line} style={{ display: 'block' }}>{line}</span>)}
                </span>
              </button>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

export default function MapPage() {
  const [map, setMap] = useState<NexusMap | null>(null);
  const [trips, setTrips] = useState<NexusTrip[]>([]);
  const [loadedAt, setLoadedAt] = useState(0);
  const [live, setLive] = useState<keyof typeof LIVE>('connecting');
  const [failed, setFailed] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [allowed, setAllowed] = useState({ busy: false, motion: false });
  const [stopNow, setStopNow] = useState<boolean | null>(null);
  const [fullNow, setFullNow] = useState<boolean | null>(null);
  const toggle = useRef<HTMLButtonElement>(null); // the button that opens or leaves the full screen
  const wasFull = useRef(false);
  const covering = useRef(false); // the map covers the page now
  const cover = useRef<HTMLElement>(null);
  const lessMotion = useSyncExternalStore(watchMotion, () => window.matchMedia(LESS_MOTION).matches, () => true);
  const wide = useSyncExternalStore(watchWide, () => window.matchMedia(WIDE).matches, () => false);
  const screen = useSyncExternalStore(watchSize, () => window.innerWidth, () => 0);
  // What was chosen here comes before what this device keeps, and before ?full=1, a bookmark for a TV
  const stopped = useSyncExternalStore(never, wasStopped, () => false);
  const asked = useSyncExternalStore(never, () => new URLSearchParams(window.location.search).get('full') === '1', () => false);
  const still = stopNow ?? stopped;
  const full = fullNow ?? asked;
  const covers = full && map !== null; // before that there is nothing to cover the page with

  useEffect(() => startLive({
    load: () => apiFetch('/api/nexus', { signal: AbortSignal.timeout(LOAD_MS) }),
    createSource: () => new EventSource('/api/proxy/api/events/stream', { withCredentials: true }),
    onMap: (next, fresh) => {
      setMap(next);
      // A picked project that is gone. The scene says so too, but only while it is shown
      setSelected(was => ([...next.modules, ...next.projects].some(m => m.id === was) ? was : null));
      setLoadedAt(Date.now());
      setFailed(false);
      if (fresh.length) setTrips(fresh);
      // "Anyway" was for this game: the next one turns 3D off again
      if (next.pace.level !== 'off') setAllowed(was => (was.busy ? { ...was, busy: false } : was));
    },
    onStatus: setLive,
    onError: e => {
      console.error(e);
      setFailed(true);
    },
    isHidden: () => document.hidden,
    onVisibility: changed => {
      const seen = () => {
        // A hidden tab hears nothing, so the game can be another one when it is looked at again
        if (document.hidden) setAllowed(was => (was.busy ? { ...was, busy: false } : was));
        changed();
      };
      document.addEventListener('visibilitychange', seen);
      return () => document.removeEventListener('visibilitychange', seen);
    },
  }), []);

  // The page covers everything by itself, and asks the browser for the whole screen too. Where the browser
  // can't or won't (an iPhone, a bookmark), it still fills the window
  const openFull = () => {
    setFullNow(true);
    void wholeScreen(document, () => covering.current);
  };
  useEffect(() => {
    if (!covers || !cover.current) {
      // The button that was pressed is gone: the one in its place gets the keyboard
      if (wasFull.current) toggle.current?.focus({ preventScroll: true });
      wasFull.current = false;
      return;
    }
    wasFull.current = true;
    covering.current = true;
    const changed = () => { if (!document.fullscreenElement) setFullNow(false); };
    // In the Go to list, Escape closes the list
    const pressed = (e: KeyboardEvent) => { if (e.key === 'Escape' && !(e.target instanceof HTMLSelectElement)) setFullNow(false); };
    document.addEventListener('fullscreenchange', changed);
    document.addEventListener('keydown', pressed);
    const before = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    const giveBack = onlyThis(cover.current);
    toggle.current?.focus({ preventScroll: true });
    return () => {
      covering.current = false;
      document.removeEventListener('fullscreenchange', changed);
      document.removeEventListener('keydown', pressed);
      document.body.style.overflow = before;
      giveBack();
      // Also where the browser's Back leads to another page
      if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
    };
  }, [covers]);

  const pick = useCallback((id: string | null) => setSelected(was => (was === id ? null : id)), []);
  const stop = (next: boolean) => {
    setStopNow(next);
    keepStopped(next);
  };

  const draw = map && drawing(map.pace, { lessMotion, problem }, allowed, still);
  const status = LIVE[live];
  const sides = full && wide ? Math.round(Math.min(400, Math.max(210, screen * 0.18))) : 0;
  const aside = sides && sides + WALL_EDGE;
  const mine = map && selected ? [...moduleRows(map), ...projectRows(map)].find(row => row.id === selected) : undefined;

  const controls = map && draw && (
    <>
      {draw.offer && <button style={button} onClick={() => setAllowed(was => ({ ...was, [draw.offer as string]: true }))}>Show 3D anyway</button>}
      {/* Beside the full-screen map there is no list to pick from with the keyboard, or with a finger on a small map */}
      {full && draw.show && (
        <select aria-label="Go to a module or project" value={selected ?? ''} onChange={e => setSelected(e.target.value || null)} style={{ ...button, background: '#05080F', maxWidth: '100%' }}>
          <option value="">Go to</option>
          <optgroup label="Modules">{map.modules.map(m => <option key={m.id} value={m.id}>{m.name}</option>)}</optgroup>
          {map.projects.length > 0 && <optgroup label="Projects">{map.projects.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}</optgroup>}
        </select>
      )}
      {draw.show && mine && <button style={button} onClick={() => setSelected(null)}>Back to the whole map</button>}
      {draw.show && (draw.moving || still) && <button style={button} onClick={() => stop(!still)}>{still ? 'Let it move' : 'Stand still'}</button>}
      {full ? <button ref={toggle} style={button} onClick={() => setFullNow(false)}>Leave full screen</button> : <button ref={toggle} style={button} onClick={openFull}>Full screen</button>}
    </>
  );
  const lists = map && (
    <>
      <List title="Modules" rows={moduleRows(map)} map={map} loadedAt={loadedAt} selected={selected} onSelect={pick} />
      {map.projects.length > 0 && <List title="Projects" rows={projectRows(map)} map={map} loadedAt={loadedAt} selected={selected} onSelect={pick} />}
    </>
  );
  const view = map && draw?.show && (
    <NexusView map={map} trips={trips} moving={draw.moving} selected={selected} full={full} aside={aside} onSelect={pick} onProblem={setProblem} />
  );

  return (
    <div>
      <div style={{ display: 'flex', alignItems: 'center', gap: '12px', marginBottom: '6px' }}>
        <h1 style={{ fontSize: '22px', fontWeight: '700', margin: 0 }}>Map</h1>
        <span role="status" style={{ fontSize: '11px', padding: '3px 8px', borderRadius: '20px', border: `1px solid ${status.color}40`, color: status.color, background: `${status.color}15`, fontWeight: '500' }}>{status.text}</span>
      </div>
      {failed && (
        <p role="alert" style={{ fontSize: '13px', color: 'var(--danger)', margin: '0 0 10px' }}>
          {map ? 'Could not update the map. This is what it showed last.' : 'Could not load the map. It tries again by itself.'}
        </p>
      )}
      {!map || !draw ? (!failed && <p style={{ fontSize: '13px', color: 'var(--text-secondary)' }}>Loading...</p>) : (
        <>
          <p style={{ fontSize: '14px', color: 'var(--text-secondary)', margin: '0 0 18px', maxWidth: '75ch' }}>
            {headline(map)} {map.numbers.waiting > 0 && <Link href="/dashboard/approvals" style={{ color: WAITING_COLOR }}>See what waits</Link>}
          </p>

          {/* The same box in both sizes, so that the map goes on where it was */}
          <section ref={cover} aria-label="3D map" style={full
            ? { position: 'fixed', inset: 0, zIndex: 1000, background: '#05080F', overflow: 'hidden', fontSize: 'clamp(12px, 1.45vh, 24px)', lineHeight: 1.45 }
            : card}>
            {view}
            {full ? (
              <>
                {sides > 0 && <NexusWall map={map} loadedAt={loadedAt} width={sides} />}
                <div style={{ position: 'absolute', top: '1.2em', bottom: '1.2em', left: aside, right: aside, padding: '0 16px', display: 'flex', flexDirection: 'column', alignItems: 'center', gap: '0.9em', pointerEvents: 'none' }}>
                  {!sides && <p style={{ margin: 0, textAlign: 'center', color: map.numbers.waiting ? WAITING_COLOR : 'var(--text-secondary)' }}>{headline(map)}</p>}
                  {/* The map shows through, and where there is none the lists take its place */}
                  <div style={{ flex: 1, minHeight: 0, width: '100%', ...(!draw.show && { overflowY: 'auto', pointerEvents: 'auto' }) }}>
                    {!draw.show && <><p role="status" style={{ margin: '0 0 1em', textAlign: 'center', fontSize: '1.2em' }}>{draw.note}</p>{lists}</>}
                  </div>
                  {draw.show && mine && (
                    <div role="status" style={{ textAlign: 'center', padding: '0 1em', textShadow: '0 0 6px #05080F, 0 0 12px #05080F' }}>
                      <b style={{ fontWeight: 600, color: mine.color }}>{mine.name}</b>: {mine.words}
                      <span style={{ display: 'block', color: 'var(--text-secondary)' }}>{linkWords(mine.id, map).join('. ') || 'No traffic'}</span>
                    </div>
                  )}
                  <div style={{ display: 'flex', flexWrap: 'wrap', justifyContent: 'center', gap: '8px', pointerEvents: 'auto' }}>{controls}</div>
                  {(failed || (draw.show && draw.note)) && <span style={{ color: failed ? 'var(--danger)' : 'var(--text-secondary)' }}>{failed ? 'Could not update the map. This is what it showed last.' : draw.note}</span>}
                </div>
              </>
            ) : (
              <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '8px 12px', padding: '12px 18px', borderTop: draw.show ? '1px solid var(--border)' : 'none', fontSize: '12px', color: 'var(--text-secondary)' }}>
                <span style={{ flex: '1 1 min(320px, 100%)', maxWidth: '95ch', lineHeight: 1.6 }}>
                  {draw.note && <span role="status" style={{ display: 'block', color: 'var(--text-primary)' }}>{draw.note}</span>}
                  {draw.show && <>Each dot on a line is an event of the last 15 minutes, {draw.moving ? 'going round, and a bright one just happened' : 'and a line lights up when another passes'}. More dots run where work is under way. A project has its own color, <span style={{ color: WAITING_COLOR }}>orange</span> waits for your OK, and red needs a look. Drag to turn it, and tap anything to fly there.</>}
                </span>
                {controls}
              </div>
            )}
          </section>

          {!full && (
            <>
              {lists}
              <p style={{ fontSize: '12px', color: 'var(--text-secondary)', lineHeight: 1.6, maxWidth: '85ch', margin: '12px 0 0' }}>
                Traffic is counted from what APEX wrote down in the last {map.hours} hours. Not everything says who asked for it, and jobs that run many times a day only write down a failure, so a module can be busier than its lines show. A line has a dot for each event of the last 15 minutes, 24 at most, and ten more while work runs there. The ball in the middle holds the day’s events, 600 at most.
                {map.projects_left_out > 0 && ` ${map.projects_left_out} ${map.projects_left_out === 1 ? 'project' : 'projects'} that changed the longest ago ${map.projects_left_out === 1 ? 'is' : 'are'} left out.`}
              </p>
            </>
          )}
        </>
      )}
    </div>
  );
}
