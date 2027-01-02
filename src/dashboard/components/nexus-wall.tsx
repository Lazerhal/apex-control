'use client';
import { nameOf, projectColor, reading, STATES, WAITING_COLOR, type NexusMap } from '@/lib/nexus';

// The live numbers at the sides of the full-screen map, for a TV or a spare monitor. Sizes are in em: the
// page sets the text's size by the screen's height. What doesn't fit scrolls, the projects first
const heading = { fontSize: '1em', fontWeight: 600, color: 'var(--text-secondary)', margin: '0 0 0.5em' } as const;
const side = { position: 'absolute', top: '2em', bottom: '4.5em', display: 'flex', flexDirection: 'column', gap: '2.4em', overflowY: 'auto' } as const;
export const WALL_EDGE = 32; // pixels from the numbers to the edge of the screen
const NAMED = 5; // requests named one by one

function Count({ value, what, color }: { value: number; what: string; color?: string }) {
  return (
    <div style={{ display: 'flex', alignItems: 'baseline', gap: '0.6em' }}>
      <span style={{ fontSize: '1.9em', fontWeight: 600, lineHeight: 1.25, minWidth: '1.6em', fontVariantNumeric: 'tabular-nums', color: value ? color : 'var(--text-secondary)' }}>{value.toLocaleString('en-US')}</span>
      <span style={{ color: 'var(--text-secondary)' }}>{what}</span>
    </div>
  );
}

function Meter({ what, pct, celsius }: { what: string; pct: number | null; celsius?: number | null }) {
  return (
    <div style={{ marginBottom: '0.7em' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', fontVariantNumeric: 'tabular-nums' }}>
        <span style={{ color: 'var(--text-secondary)' }}>{what}</span>
        <span>{reading(pct, celsius)}</span>
      </div>
      {/* An empty bar would say that it does nothing */}
      {pct !== null && (
        <div style={{ height: '3px', marginTop: '0.35em', borderRadius: '2px', background: 'var(--border)' }}>
          <div style={{ height: '100%', width: `${Math.min(100, Math.max(0, pct))}%`, borderRadius: '2px', background: 'var(--text-secondary)' }} />
        </div>
      )}
    </div>
  );
}

export default function NexusWall({ map, loadedAt, width }: { map: NexusMap; loadedAt: number; width: number }) {
  const { numbers: n } = map;
  const bad = map.modules.filter(m => m.state === 'trouble');
  const rest = n.waiting - Math.min(NAMED, map.waiting.length);
  return (
    <>
      <div style={{ ...side, left: WALL_EDGE, width }}>
        <div>
          <div style={{ fontSize: '1.9em', fontWeight: 700, lineHeight: 1.2 }}>APEX</div>
          <div style={{ color: 'var(--text-secondary)' }}>{new Date(loadedAt).toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit' })}</div>
        </div>
        <section>
          <h2 style={heading}>Waits for your OK</h2>
          {n.waiting === 0 ? <div>Nothing</div> : (
            <>
              <div style={{ fontSize: '3.4em', fontWeight: 600, lineHeight: 1.1, color: WAITING_COLOR }}>{n.waiting}</div>
              <ul style={{ listStyle: 'none', margin: '0.4em 0 0', padding: 0 }}>
                {map.waiting.slice(0, NAMED).map(w => <li key={w.key}>{w.key}, {nameOf(w.node, map)}</li>)}
                {rest > 0 && <li style={{ color: 'var(--text-secondary)' }}>and {rest} more</li>}
              </ul>
            </>
          )}
        </section>
        <section>
          <h2 style={heading}>Work now</h2>
          <Count value={n.building} what={n.building === 1 ? 'build' : 'builds'} />
          <Count value={n.queued} what="in the queue" />
          <Count value={n.jobs} what={n.jobs === 1 ? 'scheduled job' : 'scheduled jobs'} />
        </section>
        <section>
          <h2 style={heading}>Events</h2>
          <Count value={n.hour} what="in the last hour" />
          <Count value={n.day} what={`in ${map.hours} hours`} />
          <Count value={n.errors} what="of them went wrong" color={STATES.trouble.color} />
        </section>
      </div>
      <div style={{ ...side, right: WALL_EDGE, width }}>
        {bad.length > 0 && (
          <section>
            <h2 style={heading}>Needs a look</h2>
            {bad.map(m => (
              <div key={m.id} style={{ marginBottom: '0.5em' }}>
                <span style={{ fontWeight: 600, color: STATES.trouble.color }}>{m.name}</span>
                <span style={{ display: 'block', color: 'var(--text-secondary)' }}>{m.words}</span>
              </div>
            ))}
          </section>
        )}
        {map.projects.length > 0 && (
          <section style={{ flex: '0 1 auto', minHeight: '9em', overflowY: 'auto' }}>
            <h2 style={heading}>Projects</h2>
            {map.projects.map(p => (
              <div key={p.id} style={{ display: 'flex', gap: '0.7em', marginBottom: '0.5em' }}>
                <span style={{ flexShrink: 0, width: '0.7em', height: '0.7em', marginTop: '0.4em', borderRadius: '50%', background: projectColor(p.color) }} />
                <span>
                  {p.name}
                  <span style={{ display: 'block', color: p.waiting ? WAITING_COLOR : 'var(--text-secondary)' }}>{p.words}</span>
                </span>
              </div>
            ))}
            {map.projects_left_out > 0 && <div style={{ color: 'var(--text-secondary)' }}>and {map.projects_left_out} more</div>}
          </section>
        )}
        <section style={{ marginTop: 'auto', flexShrink: 0 }}>
          <h2 style={heading}>This PC</h2>
          <Meter what="Graphics card" pct={n.gpu_pct} celsius={n.gpu_c} />
          <Meter what="Processor" pct={n.cpu_pct} />
          <Meter what="Memory" pct={n.memory_pct} />
        </section>
      </div>
    </>
  );
}
