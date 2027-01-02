'use client';
import { useCallback, useEffect, useState, useSyncExternalStore } from 'react';
import NexusView from '@/components/nexus-view';
import { apiFetch } from '@/lib/api';
import { drawing, headline, linkWords, LOAD_MS, STATES, startLive, type NexusMap, type NexusModule, type NexusTrip } from '@/lib/nexus';
import { ago } from '@/lib/reports';

const LESS_MOTION = '(prefers-reduced-motion: reduce)';
const watchMotion = (changed: () => void) => {
  const query = window.matchMedia(LESS_MOTION);
  query.addEventListener('change', changed);
  return () => query.removeEventListener('change', changed);
};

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

function ModuleRow({ module, map, loadedAt, selected, onSelect }: {
  module: NexusModule; map: NexusMap; loadedAt: number; selected: boolean; onSelect: () => void;
}) {
  const state = STATES[module.state] ?? STATES.quiet;
  const links = linkWords(module.id, map);
  return (
    <li style={{ borderTop: '1px solid var(--border)', background: selected ? 'var(--bg-elevated)' : 'transparent' }}>
      <button onClick={onSelect} aria-pressed={selected} style={{
        width: '100%', minHeight: '44px', padding: '12px 18px', border: 'none', background: 'none', color: 'inherit', textAlign: 'left',
        cursor: 'pointer', display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(210px, 100%), 1fr))', gap: '4px 20px', fontSize: '13px', lineHeight: 1.5,
      }}>
        <span>
          <b style={{ fontWeight: 600 }}>{module.name}</b>
          <span style={{ display: 'block', fontSize: '12px', color: 'var(--text-secondary)' }}>{module.about}</span>
        </span>
        <span>
          <span style={{ color: state.color, fontWeight: 600 }}>{state.label}</span>
          <span style={{ display: 'block', fontSize: '12px', color: 'var(--text-secondary)' }}>{module.words}</span>
          {module.last_at && <span style={{ display: 'block', fontSize: '12px', color: 'var(--text-secondary)' }}>Last active {ago(module.last_at, loadedAt)}</span>}
        </span>
        <span style={{ fontSize: '12px', color: 'var(--text-secondary)' }}>
          {links.length === 0 ? 'No traffic' : links.map(line => <span key={line} style={{ display: 'block' }}>{line}</span>)}
        </span>
      </button>
    </li>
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
  const lessMotion = useSyncExternalStore(watchMotion, () => window.matchMedia(LESS_MOTION).matches, () => true);

  useEffect(() => startLive({
    load: () => apiFetch('/api/nexus', { signal: AbortSignal.timeout(LOAD_MS) }),
    createSource: () => new EventSource('/api/proxy/api/events/stream', { withCredentials: true }),
    onMap: (next, fresh) => {
      setMap(next);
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

  const pick = useCallback((id: string | null) => setSelected(was => (was === id ? null : id)), []);

  const draw = map && drawing(map.pace, { lessMotion, problem }, allowed);
  const status = LIVE[live];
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
          <p style={{ fontSize: '14px', color: 'var(--text-secondary)', margin: '0 0 18px', maxWidth: '75ch' }}>{headline(map)}</p>

          <section aria-label="3D map" style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '12px', marginBottom: '20px', overflow: 'hidden' }}>
            {draw.show && <NexusView map={map} trips={trips} moving={draw.moving} selected={selected} onSelect={pick} onProblem={setProblem} />}
            <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '8px 16px', padding: '12px 18px', borderTop: draw.show ? '1px solid var(--border)' : 'none', fontSize: '12px', color: 'var(--text-secondary)' }}>
              <span style={{ flex: '1 1 min(320px, 100%)', maxWidth: '85ch', lineHeight: 1.6 }}>
                {draw.note && <span role="status" style={{ display: 'block', color: 'var(--text-primary)' }}>{draw.note}</span>}
                {draw.show && <>On top is how you steer APEX, in the middle what does the work, and below what watches the sites and runs the PC. {draw.moving ? 'A dot travels a line' : 'A line lights up'} when an event passes between two modules. Drag to turn it, and tap a module to see its lines.</>}
              </span>
              {draw.offer && (
                <button style={button} onClick={() => setAllowed(was => ({ ...was, [draw.offer as string]: true }))}>Show 3D anyway</button>
              )}
              {draw.show && selected && <button style={button} onClick={() => setSelected(null)}>Show every line</button>}
            </div>
          </section>

          <section aria-labelledby="modules" style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '12px', overflow: 'hidden' }}>
            <h2 id="modules" style={{ fontSize: '14px', fontWeight: 600, margin: 0, padding: '14px 18px' }}>Modules</h2>
            <ul style={{ listStyle: 'none', margin: 0, padding: 0 }}>
              {map.modules.map(module => (
                <ModuleRow key={module.id} module={module} map={map} loadedAt={loadedAt} selected={selected === module.id} onSelect={() => pick(module.id)} />
              ))}
            </ul>
          </section>
          <p style={{ fontSize: '12px', color: 'var(--text-secondary)', lineHeight: 1.6, maxWidth: '85ch', margin: '12px 0 0' }}>
            Traffic is counted from what APEX wrote down in the last {map.hours} hours. Not everything says who asked for it, and jobs that run many times a day only write down a failure, so a module can be busier than its lines show.
          </p>
        </>
      )}
    </div>
  );
}
