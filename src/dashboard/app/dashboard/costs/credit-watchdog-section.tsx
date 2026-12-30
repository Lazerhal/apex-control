'use client';
// The credit watchdog on the Costs page: each project's paid model spend against its monthly
// budget, and per model the cheaper ones to try. Read only: changing a model is Hunter's to do.
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react';
import { apiFetch } from '@/lib/api';
import { projectLabel, usd } from '@/lib/costs';
import { tokenCount } from '@/lib/claude-tokens';
import {
  type CreditWatchdog,
  type WatchedProject,
  SOURCE_LABELS,
  barWidth,
  budgetText,
  budgetTone,
  routeTexts,
  rowKey,
  watchdogNote,
} from '@/lib/credit-watchdog';

const TONE_COLORS = {
  ok: 'var(--success)', warning: 'var(--warning)', error: '#EF4444', muted: 'var(--text-muted)',
} as const;

const table = {
  width: '100%', borderCollapse: 'collapse', fontSize: '13px',
  background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px',
} as const;
const th = {
  textAlign: 'left', padding: '9px 12px', fontSize: '11px', fontWeight: '500', color: 'var(--text-muted)',
  textTransform: 'uppercase', letterSpacing: '0.04em', borderBottom: '1px solid var(--border)',
} as const;
const td = { padding: '9px 12px', borderBottom: '1px solid var(--border)', verticalAlign: 'top' } as const;
const num = { ...td, fontFamily: 'var(--mono)', textAlign: 'right', whiteSpace: 'nowrap' } as const;
const thNum = { ...th, textAlign: 'right' } as const;
const small = { fontSize: '12px', color: 'var(--text-muted)' } as const;

function Empty({ children }: { children: ReactNode }) {
  return (
    <div style={{ padding: '18px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px' }}>
      {children}
    </div>
  );
}

function Budget({ row }: { row: WatchedProject }) {
  const color = TONE_COLORS[budgetTone(row)];
  return (
    <div style={{ minWidth: '180px' }}>
      <div style={{ height: '6px', borderRadius: '3px', background: 'var(--border)', overflow: 'hidden' }}>
        <div style={{ height: '100%', width: `${barWidth(row)}%`, background: color }} />
      </div>
      <div style={{ ...small, color, marginTop: '4px' }}>{budgetText(row, usd)}</div>
      {row.incomplete && <div style={{ ...small, color: 'var(--warning)' }}>not all read yet</div>}
    </div>
  );
}

function Project({ row }: { row: WatchedProject }) {
  return (
    <div style={{ marginBottom: '18px' }}>
      <div style={{ display: 'flex', gap: '20px', flexWrap: 'wrap', alignItems: 'flex-start', marginBottom: '8px' }}>
        <div style={{ minWidth: '160px' }}>
          <span style={{ fontFamily: 'var(--mono)', fontSize: '12px', color: row.project ? 'var(--text-secondary)' : 'var(--warning)' }}>{projectLabel(row.project)}</span>
          {row.project && <span style={{ marginLeft: '8px', fontSize: '13px' }}>{row.project.name}</span>}
        </div>
        <div>
          <div style={{ fontFamily: 'var(--mono)', fontSize: '13px' }}>{usd(row.paid_usd)}</div>
          <div style={small}>paid</div>
        </div>
        <Budget row={row} />
        <div>
          <div style={{ fontFamily: 'var(--mono)', fontSize: '13px', color: 'var(--text-secondary)' }}>{usd(row.plan_usd)}</div>
          <div style={small}>on a plan, at list price</div>
        </div>
      </div>
      {row.models.length > 0 && (
        <div style={{ overflowX: 'auto' }}>
          <table style={table}>
            <thead>
              <tr>
                <th style={th}>Model</th>
                <th style={th}>From</th>
                <th style={thNum}>Used</th>
                <th style={thNum}>Cost</th>
                <th style={th}>Cheaper</th>
              </tr>
            </thead>
            <tbody>
              {row.models.map(m => (
                <tr key={`${m.provider}/${m.model}/${m.source}`}>
                  <td style={td}><span style={{ color: 'var(--text-muted)' }}>{m.provider} / </span>{m.model}</td>
                  <td style={{ ...td, ...small }}>{SOURCE_LABELS[m.source]}</td>
                  <td style={{ ...num, color: 'var(--text-muted)' }}>
                    {m.tokens !== null ? `${tokenCount(m.tokens)} tokens` : `${m.runs.toLocaleString('en-US')} ${m.runs === 1 ? 'run' : 'runs'}`}
                    {m.unpriced > 0 && <div style={small}>{m.unpriced} with no cost</div>}
                  </td>
                  <td style={{ ...num, color: m.source === 'plan' ? 'var(--text-muted)' : undefined }}>
                    {m.usd === null ? 'no known price' : usd(m.usd)}
                  </td>
                  <td style={{ ...td, fontSize: '12px', color: 'var(--text-secondary)' }}>
                    {m.routes.length === 0 ? '—' : routeTexts(m, usd).map(text => <div key={text}>{text}</div>)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

// refresh: changes whenever the Costs page reloads (its timer or Refresh), so this reloads too
export default function CreditWatchdogSection({ refresh }: { refresh?: string }) {
  const [data, setData] = useState<CreditWatchdog | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const latestLoad = useRef(0);

  const load = useCallback((): Promise<void> => {
    const id = ++latestLoad.current;
    return apiFetch('/api/costs/watchdog').then(
      (body: CreditWatchdog) => {
        if (id !== latestLoad.current) return;
        setData(body);
        setLoadError(null);
      },
      (e: unknown) => {
        if (id !== latestLoad.current) return;
        console.error(e);
        setLoadError('Could not load the model budgets.');
      },
    );
  }, []);

  useEffect(() => { load(); }, [load, refresh]);

  if (loadError && !data) return <Empty>{loadError}</Empty>;
  if (!data) return <Empty>Loading the model budgets...</Empty>;
  return (
    <div>
      {loadError && <div role="alert" style={{ marginBottom: '10px', color: '#EF4444', fontSize: '13px' }}>{loadError}</div>}
      <p style={{ ...small, margin: '0 0 14px' }}>
        {watchdogNote(data)} Savings are estimates for all of a model&apos;s work, from Anthropic&apos;s{' '}
        <a href={data.prices_url} target="_blank" rel="noreferrer" style={{ color: 'var(--accent)' }}>price list</a>{' '}
        as read on {data.prices_read}: try a few real requests first.
      </p>
      {data.projects.length === 0
        ? <Empty>No model use in the last {data.days} days.</Empty>
        : data.projects.map(row => <Project key={rowKey(row)} row={row} />)}
    </div>
  );
}
