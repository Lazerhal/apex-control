'use client';
import { type CSSProperties, useEffect, useRef, useState } from 'react';
import { ApiError, apiFetch } from '@/lib/api';
import {
  type IdeaFactor,
  type IdeaScore,
  type ScoreOrder,
  REASON_MAX,
  RECOMMENDATION_COLORS,
  VALUES,
  factorPoints,
  ownValuePayload,
  scoreError,
  scoreHeadline,
  scoreNote,
  valueFrom,
} from '@/lib/idea-score';

const muted: CSSProperties = { fontSize: '12px', color: 'var(--text-muted)' };

const link: CSSProperties = {
  background: 'none', border: 'none', padding: 0, cursor: 'pointer', color: 'var(--accent)', fontSize: '12px',
};

const field: CSSProperties = {
  padding: '5px 8px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'var(--bg-base)', color: 'var(--text-primary)', fontSize: '12px', fontFamily: 'inherit',
};

type Change = (method: string, path: string, body?: string) => Promise<boolean>;

function Factor({ factor, busy, decided, change }: { factor: IdeaFactor; busy: boolean; decided: boolean; change: Change }) {
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState('5');
  const [reason, setReason] = useState('');

  const edit = () => {
    setValue(String(factor.value ?? 5));
    setReason(factor.by === 'hunter' ? factor.reason : '');
    setEditing(true);
  };
  const save = async () => {
    const body = JSON.stringify(ownValuePayload(Number(value), reason));
    if (await change('PUT', `/${factor.id}`, body)) setEditing(false);
  };

  return (
    <div style={{ display: 'flex', gap: '12px', fontSize: '12px', padding: '8px 0', borderTop: '1px solid var(--border)' }}>
      <div style={{ width: '130px', flexShrink: 0 }}>
        <div style={{ fontWeight: '600', color: 'var(--text-secondary)' }}>{factor.name}</div>
        <div style={{ ...muted, fontSize: '11px' }}>{valueFrom(factor)}</div>
      </div>
      <div style={{ width: '64px', flexShrink: 0 }} title={`10: ${factor.best}. 1: ${factor.worst}.`}>
        <div style={{ fontFamily: 'var(--mono)', fontWeight: '700' }}>{factor.value ?? '?'}</div>
        <div style={{ ...muted, fontSize: '11px' }}>{factorPoints(factor)}</div>
      </div>
      <div style={{ flex: 1, minWidth: 0, overflowWrap: 'anywhere' }}>
        <div>{factor.reason || 'No reason given'}</div>
        {factor.value === null && <div style={{ color: 'var(--text-muted)' }}>{factor.ask}</div>}
        {factor.quote && <div style={{ color: 'var(--text-muted)' }}>“{factor.quote}”</div>}
        {decided ? null : editing ? (
          <form
            onSubmit={e => { e.preventDefault(); save(); }}
            style={{ display: 'flex', gap: '8px', flexWrap: 'wrap', alignItems: 'center', marginTop: '6px' }}
          >
            <select value={value} onChange={e => setValue(e.target.value)} disabled={busy} aria-label={`Your value for ${factor.name}`} style={field}>
              {VALUES.map(n => <option key={n} value={n}>{n}</option>)}
            </select>
            <input
              value={reason}
              onChange={e => setReason(e.target.value)}
              maxLength={REASON_MAX}
              placeholder="Why, if you like"
              aria-label={`Why, for ${factor.name}`}
              readOnly={busy}
              style={{ ...field, flex: 1, minWidth: '140px' }}
            />
            <button type="submit" disabled={busy} style={link}>Save</button>
            <button type="button" disabled={busy} onClick={() => setEditing(false)} style={{ ...link, color: 'var(--text-muted)' }}>Cancel</button>
            <div style={{ ...muted, width: '100%' }}>10: {factor.best}. 1: {factor.worst}.</div>
          </form>
        ) : (
          <div style={{ display: 'flex', gap: '12px', marginTop: '4px' }}>
            <button onClick={edit} disabled={busy} style={link}>{factor.value === null ? 'Set a value' : 'Change'}</button>
            {factor.by === 'hunter' && (
              <button onClick={() => change('DELETE', `/${factor.id}`)} disabled={busy} style={link}>Drop mine</button>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

// How often an idea that waits for its score is looked at again
const WAITING_MS = 30_000;

// One idea's score with everything behind it. onScore: called with each score that was loaded, so
// the list above shows the same; order says which of them are still the newest, also when the idea
// was closed and opened again meanwhile. refresh: a number that changes when Refresh is pressed
export default function ScoreSection({ ideaId, refresh, order, onScore }: {
  ideaId: string; refresh: number; order: ScoreOrder; onScore: (id: string, score: IdeaScore) => void;
}) {
  const [score, setScore] = useState<IdeaScore | null>(null);
  const [failed, setFailed] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [open, setOpen] = useState(false);
  const [looks, setLooks] = useState(0);
  // A load that ends after a change must not bring the old score back
  const changes = useRef(0);

  useEffect(() => {
    let newest = true;
    const before = changes.current;
    const stillNewest = order.load(ideaId);
    apiFetch(`/api/ideas/${ideaId}/score`).then(
      (body: IdeaScore) => {
        if (!newest || changes.current !== before) return;
        setScore(body);
        setFailed(false);
        if (stillNewest()) onScore(ideaId, body);
      },
      (e: unknown) => {
        console.error(e);
        if (newest && changes.current === before) setFailed(true);
      },
    );
    return () => { newest = false; };
  }, [ideaId, refresh, looks, order, onScore]);

  useEffect(() => {
    if (!score?.waiting) return;
    const timer = setInterval(() => setLooks(n => n + 1), WAITING_MS);
    return () => clearInterval(timer);
  }, [score?.waiting]);

  const change: Change = async (method, path, body) => {
    changes.current++;
    const stillNewest = order.change(ideaId);
    setBusy(true);
    setProblem(null);
    try {
      const changed: IdeaScore = await apiFetch(`/api/ideas/${ideaId}/score${path}`, { method, body });
      changes.current++; // a load that began meanwhile may not know of the change
      setScore(changed);
      setFailed(false);
      if (stillNewest()) onScore(ideaId, changed);
      return true;
    } catch (e) {
      console.error(e);
      setProblem(scoreError(e instanceof ApiError ? e.status : null, e instanceof ApiError ? e.detail : null));
      return false;
    } finally {
      setBusy(false);
    }
  };

  if (!score) {
    return (
      <div style={{ ...muted, marginBottom: '6px' }}>
        {failed ? 'Could not load the score. ' : 'Loading the score...'}
        {failed && <button onClick={() => { setFailed(false); setLooks(n => n + 1); }} style={link}>Try again</button>}
      </div>
    );
  }
  const note = scoreNote(score);
  return (
    <div style={{ borderTop: '1px solid var(--border)', paddingTop: '10px', marginBottom: '6px' }}>
      <div style={{ display: 'flex', gap: '12px', alignItems: 'baseline', flexWrap: 'wrap' }}>
        <span style={{ fontSize: '12px', fontWeight: '600' }}>Score</span>
        {score.recommendation && (
          <span style={{ fontSize: '12px', fontWeight: '600', color: RECOMMENDATION_COLORS[score.recommendation] ?? 'var(--text-secondary)' }}>
            {score.total}, {score.recommendation}
          </span>
        )}
        <span style={{ flex: 1 }} />
        <button onClick={() => setOpen(!open)} aria-expanded={open} style={link}>{open ? 'Hide the factors' : 'The ten factors'}</button>
        {!score.decided && <button onClick={() => change('POST', '')} disabled={busy || score.asked} style={{ ...link, opacity: busy || score.asked ? 0.5 : 1 }}>Score again</button>}
      </div>
      <div style={{ fontSize: '12px', color: 'var(--text-secondary)', marginTop: '4px', overflowWrap: 'anywhere' }}>{scoreHeadline(score)}</div>
      {score.next_step && <div style={{ fontSize: '12px', marginTop: '4px' }}><span style={{ color: 'var(--text-muted)' }}>Next: </span>{score.next_step}</div>}
      {note && <div style={{ ...muted, marginTop: '4px' }}>{note}</div>}
      {failed && <div role="alert" style={{ fontSize: '12px', color: '#EF4444', marginTop: '4px' }}>Could not refresh the score: this is from the last load.</div>}
      {problem && <div role="alert" style={{ fontSize: '12px', color: '#EF4444', marginTop: '4px' }}>{problem}</div>}
      {open && (
        <div style={{ marginTop: '10px' }}>
          <div style={{ ...muted, marginBottom: '6px' }}>Each from 1 to 10, and higher is always better. {score.decided ? 'The idea is decided, so its score stays as it is.' : 'Your own values count instead of the model’s and stay when it is scored again.'}</div>
          {score.factors.map(factor => <Factor key={factor.id} factor={factor} busy={busy} decided={score.decided} change={change} />)}
        </div>
      )}
    </div>
  );
}
