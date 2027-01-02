'use client';
import { type CSSProperties, useEffect, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import { ApiError, apiFetch } from '@/lib/api';
import {
  type PrototypeLine,
  type PrototypeScore,
  type PrototypeScores,
  REASON_MAX,
  RESULT_COLORS,
  VALUES,
  ageLine,
  lineShort,
  modelWords,
  ownValuePayload,
  prototypeError,
  unsureLine,
  valueFrom,
} from '@/lib/prototype';

const muted: CSSProperties = { fontSize: '12px', color: 'var(--text-muted)' };

const link: CSSProperties = {
  background: 'none', border: 'none', padding: 0, cursor: 'pointer', color: 'var(--accent)', fontSize: '12px',
};

const field: CSSProperties = {
  padding: '5px 8px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'var(--bg-base)', color: 'var(--text-primary)', fontSize: '12px', fontFamily: 'inherit',
};

type Change = (line: string, method: 'PUT' | 'DELETE', body?: string) => Promise<boolean>;

function Line({ line, busy, change }: { line: PrototypeLine; busy: boolean; change: Change }) {
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState('5');
  const [reason, setReason] = useState('');

  const edit = () => {
    setValue(String(line.value ?? 5));
    setReason(line.own_reason);
    setEditing(true);
  };
  const save = async () => {
    const body = JSON.stringify(ownValuePayload(Number(value), reason));
    if (await change(line.id, 'PUT', body)) setEditing(false);
  };

  return (
    <div style={{ display: 'flex', gap: '12px', fontSize: '12px', padding: '8px 0', borderTop: '1px solid var(--border)' }}>
      <div style={{ width: '120px', flexShrink: 0 }} title={line.about}>
        <div style={{ fontWeight: '600', color: 'var(--text-secondary)' }}>{line.name}</div>
        <div style={{ ...muted, fontSize: '11px' }}>{valueFrom(line)}</div>
      </div>
      <div style={{ width: '28px', flexShrink: 0, fontFamily: 'var(--mono)', fontWeight: '700' }}>{line.counts ? line.value ?? '?' : '–'}</div>
      <div style={{ flex: 1, minWidth: 0, overflowWrap: 'anywhere' }}>
        {line.by === 'hunter' && line.own_reason && <div>You: {line.own_reason}</div>}
        <div style={{ color: line.by === 'hunter' ? 'var(--text-muted)' : undefined }}>{line.reason}</div>
        {line.evidence.map((said, n) => <div key={n} style={{ color: 'var(--text-muted)' }}>{said}</div>)}
        {editing ? (
          <form
            onSubmit={e => { e.preventDefault(); save(); }}
            style={{ display: 'flex', gap: '8px', flexWrap: 'wrap', alignItems: 'center', marginTop: '6px' }}
          >
            <select value={value} onChange={e => setValue(e.target.value)} disabled={busy} aria-label={`Your value for ${line.name}`} style={field}>
              {VALUES.map(n => <option key={n} value={n}>{n}</option>)}
            </select>
            <input
              value={reason}
              onChange={e => setReason(e.target.value)}
              maxLength={REASON_MAX}
              placeholder="Why, if you like"
              aria-label={`Why, for ${line.name}`}
              readOnly={busy}
              style={{ ...field, flex: 1, minWidth: '140px' }}
            />
            <button type="submit" disabled={busy} style={link}>Save</button>
            <button type="button" disabled={busy} onClick={() => setEditing(false)} style={{ ...link, color: 'var(--text-muted)' }}>Cancel</button>
          </form>
        ) : (
          <div style={{ display: 'flex', gap: '12px', marginTop: '4px' }}>
            <button onClick={edit} disabled={busy} style={link}>{line.value === null ? 'Set a value' : 'Change'}</button>
            {line.by === 'hunter' && (
              <button onClick={() => change(line.id, 'DELETE')} disabled={busy} style={link}>Drop mine</button>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

function Card({ build, busy, problem, change }: {
  build: PrototypeScore; busy: boolean; problem: string | null; change: Change;
}) {
  const router = useRouter();
  const [open, setOpen] = useState(false);
  const color = RESULT_COLORS[build.result] ?? 'var(--text-muted)';
  const words = modelWords(build);
  return (
    <div style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '12px 16px', borderLeft: `3px solid ${color}` }}>
      <div style={{ display: 'flex', gap: '12px', alignItems: 'baseline', flexWrap: 'wrap' }}>
        <button onClick={() => router.push(`/dashboard/projects/${build.project.id}`)} style={{ ...link, color: 'var(--text-primary)', fontSize: '14px', fontWeight: '600' }}>
          {build.project.name}
        </button>
        {build.score !== null && <span style={{ fontFamily: 'var(--mono)', fontSize: '14px', fontWeight: '700', color }}>{build.score}</span>}
        <span style={{ fontSize: '12px', color, fontWeight: '600' }}>{build.result}</span>
        <span style={muted}>{ageLine(build)}</span>
        <span style={{ flex: 1 }} />
        <button onClick={() => setOpen(!open)} aria-expanded={open} style={link}>{open ? 'Hide the lines' : 'The five lines'}</button>
      </div>
      <div style={{ ...muted, marginTop: '4px' }}>{build.lines.filter(line => line.counts).map(lineShort).join(' · ')}</div>
      <div style={{ fontSize: '12px', color: 'var(--text-secondary)', marginTop: '4px', overflowWrap: 'anywhere' }}>{build.summary}</div>
      {words.length > 0 && (
        <div style={{ fontSize: '12px', marginTop: '4px', overflowWrap: 'anywhere' }}>
          {words.join(' ')} <span style={muted}>In the local model&apos;s words, which can be wrong.</span>
        </div>
      )}
      <div style={{ fontSize: '12px', marginTop: '4px' }}><span style={{ color: 'var(--text-muted)' }}>Next: </span>{build.next_step}</div>
      {problem && <div role="alert" style={{ fontSize: '12px', color: '#EF4444', marginTop: '4px' }}>{problem}</div>}
      {open && (
        <div style={{ marginTop: '10px' }}>
          <div style={{ ...muted, marginBottom: '6px' }}>Each from 1 to 10, and higher is better. A value you set counts instead of the one worked out, until you drop it.</div>
          {build.lines.map(line => <Line key={line.id} line={line} busy={busy} change={change} />)}
        </div>
      )}
    </div>
  );
}

// Oracle's prototype scorecard: how each new build turned out
export default function PrototypeSection() {
  const [scores, setScores] = useState<PrototypeScores | null>(null);
  const [failed, setFailed] = useState(false);
  const [busy, setBusy] = useState(false);
  // As busy, but at once: a second press before the page is drawn again must not send another change
  const sending = useRef(false);
  const [problem, setProblem] = useState<{ project: string; text: string } | null>(null);

  useEffect(() => {
    let current = true;
    apiFetch('/api/prototype-scores').then(
      (body: PrototypeScores) => { if (current) setScores(body); },
      (e: unknown) => { console.error(e); if (current) setFailed(true); },
    );
    return () => { current = false; };
  }, []);

  const change = (project: string): Change => async (line, method, body) => {
    if (sending.current) return false;
    sending.current = true;
    setBusy(true);
    setProblem(null);
    try {
      setScores(await apiFetch(`/api/prototype-scores/${project}/${line}`, { method, body }));
      return true;
    } catch (e) {
      console.error(e);
      setProblem({ project, text: prototypeError(e instanceof ApiError ? e.status : null) });
      return false;
    } finally {
      sending.current = false;
      setBusy(false);
    }
  };

  const unsure = scores && unsureLine(scores);
  return (
    <section style={{ marginTop: '32px' }}>
      <h2 style={{ fontSize: '16px', fontWeight: '600', margin: '0 0 4px' }}>New builds</h2>
      <p style={{ ...muted, margin: '0 0 10px' }}>
        How each project turned out in the first {scores?.new_days ?? 90} days after its first commit. It only suggests; nothing is changed.
      </p>
      {failed && !scores && <p role="alert" style={{ fontSize: '13px', color: '#EF4444', margin: 0 }}>Could not load the scorecards.</p>}
      {!scores && !failed && <p style={muted}>Loading...</p>}
      {scores && scores.builds.length === 0 && <p style={{ fontSize: '13px', margin: 0 }}>No new builds now.</p>}
      {scores && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
          {scores.builds.map(build => (
            <Card
              key={build.project.id}
              build={build}
              busy={busy}
              problem={problem?.project === build.project.id ? problem.text : null}
              change={change(build.project.id)}
            />
          ))}
        </div>
      )}
      {unsure && <p style={{ ...muted, margin: '10px 0 0', overflowWrap: 'anywhere' }}>{unsure}</p>}
    </section>
  );
}
