'use client';
// Claude Code's tokens on the Costs page, next to the model spend: every Claude Code run on the
// build node, per project, kind of run, day, model and session. Two sources side by side, the
// session logs and the live OpenTelemetry metrics, so each checks the other. Read only; never
// the prompts or code.
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react';
import { apiFetch } from '@/lib/api';
import { projectLabel } from '@/lib/costs';
import {
  type BySource,
  type ClaudeTokens,
  checkText,
  dayBars,
  kindsText,
  originLabel,
  size,
  sourceNotes,
  tokenCount,
} from '@/lib/claude-tokens';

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
const num = { ...td, fontFamily: 'var(--mono)', textAlign: 'right', whiteSpace: 'nowrap' } as const;
const thNum = { ...th, textAlign: 'right' } as const;

function Sub({ title, note, children }: { title: string; note?: string; children: ReactNode }) {
  return (
    <div style={{ marginBottom: '20px' }}>
      <h3 style={{ fontSize: '13px', fontWeight: '600', margin: '0 0 4px', color: 'var(--text-secondary)' }}>{title}</h3>
      {note && <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '0 0 8px' }}>{note}</p>}
      {children}
    </div>
  );
}

function Empty({ children }: { children: ReactNode }) {
  return (
    <div style={{ padding: '18px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px' }}>
      {children}
    </div>
  );
}

// The two sources' totals for one row: logs, then live
function Cells({ row }: { row: BySource }) {
  return (
    <>
      <td style={num} title={kindsText(row.logs)}>{tokenCount(row.logs.total)}</td>
      <td style={num} title={kindsText(row.live)}>{tokenCount(row.live.total)}</td>
    </>
  );
}

function Heads() {
  return (
    <>
      <th style={thNum}>Logs</th>
      <th style={thNum}>Live</th>
    </>
  );
}

// refresh: changes whenever the Costs page reloads (its timer or Refresh), so this reloads too
export default function ClaudeTokensSection({ days, refresh }: { days: number; refresh?: string }) {
  const [data, setData] = useState<ClaudeTokens | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const latestLoad = useRef(0);

  const load = useCallback((span: number): Promise<void> => {
    const id = ++latestLoad.current;
    return apiFetch(`/api/costs/claude-code?days=${span}`).then(
      (body: ClaudeTokens) => {
        if (id !== latestLoad.current) return;
        setData(body);
        setLoadError(null);
      },
      (e: unknown) => {
        if (id !== latestLoad.current) return;
        console.error(e);
        setLoadError('Could not load Claude Code\'s tokens.');
      },
    );
  }, []);

  useEffect(() => { load(days); }, [load, days, refresh]);

  // A report for another window is never shown under this one's heading
  const current = data && data.days === days ? data : null;
  if (loadError && !current) return <Empty>{loadError}</Empty>;
  if (!current) return <Empty>Loading Claude Code&apos;s tokens...</Empty>;
  return <Report data={current} loadError={loadError} />;
}

function Report({ data, loadError }: { data: ClaudeTokens; loadError: string | null }) {

  const notes = sourceNotes(data);
  const t = data.totals;
  const bars = dayBars(data.by_day);

  return (
    <div>
      {loadError && <div role="alert" style={{ marginBottom: '10px', color: '#EF4444', fontSize: '13px' }}>{loadError}</div>}
      <div style={{ display: 'flex', flexDirection: 'column', gap: '2px', marginBottom: '14px' }}>
        {notes.map(n => <span key={n.text} style={{ fontSize: '12px', color: TONE_COLORS[n.tone] }}>{n.text}</span>)}
      </div>

      {size(t) === 0 ? <Empty>No Claude Code tokens counted in the last {data.days} days.</Empty> : (
        <>
          <div style={{ overflowX: 'auto', marginBottom: '20px' }}>
            <table style={table}>
              <thead>
                <tr>
                  <th style={th}>Source</th>
                  <th style={thNum}>Input</th>
                  <th style={thNum}>Output</th>
                  <th style={thNum}>Cache read</th>
                  <th style={thNum}>Cache write</th>
                  <th style={thNum}>Total</th>
                </tr>
              </thead>
              <tbody>
                {([['Session logs', t.logs], ['Live metrics', t.live]] as const).map(([label, row]) => (
                  <tr key={label}>
                    <td style={td}>{label}</td>
                    <td style={num}>{tokenCount(row.input)}</td>
                    <td style={num}>{tokenCount(row.output)}</td>
                    <td style={num}>{tokenCount(row.cache_read)}</td>
                    <td style={num}>{tokenCount(row.cache_creation)}</td>
                    <td style={{ ...num, fontWeight: 600 }}>{tokenCount(row.total)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '8px 0 0' }}>
              {checkText(data.check)} Live also counts Claude Code&apos;s small background calls, so it can run a little higher.
              {data.live_unnamed > 0 && ` ${tokenCount(data.live_unnamed)} live tokens came with no session id: they count above, but in no session.`}
            </p>
          </div>

          <Sub title="By project" note="A session belongs to the project whose checkout or worktree it ran in.">
            <div style={{ overflowX: 'auto' }}>
              <table style={table}>
                <thead><tr><th style={th}>Project</th><th style={thNum}>Sessions</th><Heads /></tr></thead>
                <tbody>
                  {data.projects.map(r => (
                    <tr key={r.project?.id ?? 'none'}>
                      <td style={{ ...td, fontFamily: 'var(--mono)', color: r.project ? 'var(--text-secondary)' : 'var(--warning)' }}>
                        {r.project ? `${projectLabel(r.project)} ${r.project.name}` : 'no project'}{r.project?.deleted ? ' (deleted)' : ''}
                      </td>
                      <td style={num}>{r.sessions}</td>
                      <Cells row={r} />
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Sub>

          <Sub title="By kind of run">
            <div style={{ overflowX: 'auto' }}>
              <table style={table}>
                <thead><tr><th style={th}>Run</th><th style={thNum}>Sessions</th><Heads /></tr></thead>
                <tbody>
                  {data.origins.map(r => (
                    <tr key={r.origin}>
                      <td style={td}>{originLabel(r.origin)}</td>
                      <td style={num}>{r.sessions}</td>
                      <Cells row={r} />
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Sub>

          <Sub title="By day" note={`Days in ${data.timezone}; the larger of the two sources.`}>
            <div style={{ display: 'flex', alignItems: 'flex-end', gap: '3px', height: '90px', padding: '8px', background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px' }}>
              {bars.map(b => (
                <div key={b.day} title={`${b.day}: ${tokenCount(b.tokens)}`} style={{
                  flex: 1, minWidth: '3px', height: `${Math.max(2, b.share * 100)}%`,
                  background: 'var(--accent)', borderRadius: '2px 2px 0 0',
                }} />
              ))}
            </div>
          </Sub>

          <Sub title="By model">
            <div style={{ overflowX: 'auto' }}>
              <table style={table}>
                <thead><tr><th style={th}>Model</th><Heads /></tr></thead>
                <tbody>
                  {data.models.map(r => (
                    <tr key={r.model}><td style={{ ...td, fontFamily: 'var(--mono)' }}>{r.model}</td><Cells row={r} /></tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Sub>

          <Sub title="Largest sessions" note={`The ${data.sessions.length} largest of ${data.session_count}.`}>
            <div style={{ overflowX: 'auto' }}>
              <table style={table}>
                <thead><tr><th style={th}>Session</th><th style={th}>Project</th><th style={th}>Run</th><th style={th}>Last active</th><Heads /></tr></thead>
                <tbody>
                  {data.sessions.map(s => (
                    <tr key={`${s.session}/${s.first_at}`}>
                      <td style={{ ...td, fontFamily: 'var(--mono)', fontSize: '12px' }}>
                        {s.session}
                        {s.agree === false && <span style={{ marginLeft: '6px', color: 'var(--warning)' }} title="The two sources differ by more than 5%">differs</span>}
                      </td>
                      <td style={{ ...td, fontFamily: 'var(--mono)', fontSize: '12px', color: 'var(--text-secondary)' }}>{s.project ? projectLabel(s.project) : '—'}</td>
                      <td style={{ ...td, fontSize: '12px', color: 'var(--text-secondary)' }}>
                        {originLabel(s.origin)}{s.entrypoint ? ` (${s.entrypoint})` : ''}
                      </td>
                      <td style={{ ...td, fontSize: '12px', color: 'var(--text-muted)', whiteSpace: 'nowrap' }}>{new Date(s.last_at).toLocaleString()}</td>
                      <Cells row={s} />
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Sub>
        </>
      )}
    </div>
  );
}
