'use client';
// "Work this PC could do" on the Costs page: each kind of work, how well the models on this PC do
// it next to Claude, and the money it is about. Read only: moving a job is Hunter's to do.
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react';
import { apiFetch } from '@/lib/api';
import { usd } from '@/lib/costs';
import {
  type LocalWork,
  VERDICTS,
  claudeState,
  claudeText,
  detailText,
  markText,
  stateText,
} from '@/lib/local-work';

const TONE_COLORS = { ok: 'var(--success)', warning: 'var(--warning)', muted: 'var(--text-muted)' } as const;

const table = {
  width: '100%', borderCollapse: 'collapse', fontSize: '13px',
  background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px',
} as const;
const th = {
  textAlign: 'left', padding: '9px 12px', fontSize: '11px', fontWeight: '500', color: 'var(--text-muted)',
  textTransform: 'uppercase', letterSpacing: '0.04em', borderBottom: '1px solid var(--border)',
} as const;
const td = { padding: '9px 12px', borderBottom: '1px solid var(--border)', verticalAlign: 'top' } as const;
const small = { fontSize: '12px', color: 'var(--text-muted)' } as const;

function Empty({ children }: { children: ReactNode }) {
  return (
    <div style={{ padding: '18px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px' }}>
      {children}
    </div>
  );
}

// refresh: changes whenever the Costs page reloads (its timer or Refresh), so this reloads too
export default function LocalWorkSection({ refresh }: { refresh?: string }) {
  const [data, setData] = useState<LocalWork | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const latestLoad = useRef(0);

  const load = useCallback((): Promise<void> => {
    const id = ++latestLoad.current;
    return apiFetch('/api/costs/local-work').then(
      (body: LocalWork) => {
        if (id !== latestLoad.current) return;
        setData(body);
        setLoadError(null);
      },
      (e: unknown) => {
        if (id !== latestLoad.current) return;
        console.error(e);
        setLoadError('Could not load what this PC could do.');
      },
    );
  }, []);

  useEffect(() => { load(); }, [load, refresh]);

  if (loadError && !data) return <Empty>{loadError}</Empty>;
  if (!data) return <Empty>Loading what this PC could do...</Empty>;
  return (
    <div>
      {loadError && <div role="alert" style={{ marginBottom: '10px', color: '#EF4444', fontSize: '13px' }}>{loadError}</div>}
      <p style={{ ...small, margin: '0 0 14px' }}>
        {stateText(data, iso => new Date(iso).toLocaleString())} {claudeState(data.claude, usd)}
      </p>
      <div style={{ overflowX: 'auto' }}>
        <table style={table}>
          <thead>
            <tr>
              <th style={th}>Work</th>
              <th style={th}>Result</th>
              <th style={th}>On this PC</th>
              <th style={th}>Claude</th>
            </tr>
          </thead>
          <tbody>
            {data.kinds.map(kind => {
              const verdict = VERDICTS[kind.models[0].verdict];
              return (
                <tr key={kind.key}>
                  <td style={{ ...td, minWidth: '190px' }}>
                    {kind.name}
                    <div style={small}>{kind.about}</div>
                  </td>
                  <td style={{ ...td, minWidth: '240px' }}>
                    <span style={{ fontSize: '12px', color: TONE_COLORS[verdict.tone] }}>{verdict.label}</span>
                    <div style={{ fontSize: '12px', color: 'var(--text-secondary)' }}>{kind.summary}</div>
                    {kind.money && <div style={{ fontSize: '12px', color: 'var(--text-secondary)' }}>{kind.money}</div>}
                    {kind.note && <div style={small}>{kind.note}</div>}
                  </td>
                  <td style={{ ...td, minWidth: '190px' }}>
                    {kind.models.map(m => (
                      <div key={m.model} style={{ marginBottom: '4px' }}>
                        {m.model} <span style={{ fontFamily: 'var(--mono)' }}>{markText(m.mark)}</span>
                        <div style={small}>{detailText(m, kind.samples)}</div>
                      </div>
                    ))}
                  </td>
                  <td style={{ ...td, fontFamily: 'var(--mono)', whiteSpace: 'nowrap' }}>{claudeText(kind)}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}
