'use client';
import { type CSSProperties, useEffect, useState } from 'react';
import { useRouter } from 'next/navigation';
import { apiFetch } from '@/lib/api';
import {
  type KillScore,
  type KillScores,
  VERDICT_COLORS,
  answeredLine,
  killHeadline,
  partPoints,
  verdictLabel,
} from '@/lib/kill-score';
import { projectLabel } from '@/lib/reports';

const muted: CSSProperties = { fontSize: '12px', color: 'var(--text-muted)' };

const link: CSSProperties = {
  background: 'none', border: 'none', padding: 0, cursor: 'pointer', color: 'var(--accent)', fontSize: '12px',
};

function Card({ item }: { item: KillScore }) {
  const router = useRouter();
  const [open, setOpen] = useState(false);
  const color = VERDICT_COLORS[item.verdict] ?? 'var(--text-muted)';
  const answered = answeredLine(item);
  return (
    <div style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '12px 16px', borderLeft: `3px solid ${color}` }}>
      <div style={{ display: 'flex', gap: '12px', alignItems: 'baseline', flexWrap: 'wrap' }}>
        <button onClick={() => router.push(`/dashboard/projects/${item.project.id}`)} style={{ ...link, color: 'var(--text-primary)', fontSize: '14px', fontWeight: '600' }}>
          <span style={{ fontFamily: 'var(--mono)', color: 'var(--accent)', marginRight: '8px' }}>{projectLabel(item.project)}</span>{item.project.name}
        </button>
        {item.score !== null && <span style={{ fontFamily: 'var(--mono)', fontSize: '14px', fontWeight: '700', color }}>{item.score}</span>}
        <span style={{ fontSize: '12px', color, fontWeight: '600' }}>{verdictLabel(item.verdict)}</span>
        <span style={muted}>{item.stage}</span>
        <span style={{ flex: 1 }} />
        <button onClick={() => setOpen(!open)} aria-expanded={open} style={link}>{open ? 'Hide why' : 'Why'}</button>
      </div>
      <div style={{ fontSize: '12px', color: 'var(--text-secondary)', marginTop: '4px', overflowWrap: 'anywhere' }}>{item.summary}.</div>
      {answered && <div style={{ ...muted, marginTop: '4px' }}>{answered}</div>}
      {open && (
        <div style={{ marginTop: '10px', display: 'flex', flexDirection: 'column', gap: '8px' }}>
          {item.parts.map(part => (
            <div key={part.id} style={{ display: 'flex', gap: '12px', fontSize: '12px' }}>
              <span style={{ width: '56px', flexShrink: 0, fontWeight: '600', color: 'var(--text-secondary)' }}>{part.id}</span>
              <span style={{ width: '84px', flexShrink: 0, fontFamily: 'var(--mono)', color: 'var(--text-muted)' }}>{partPoints(part)}</span>
              <div style={{ flex: 1, minWidth: 0, overflowWrap: 'anywhere' }}>
                <div>{part.reason}</div>
                {part.evidence.map((said, n) => <div key={n} style={{ color: 'var(--text-muted)' }}>{said}</div>)}
              </div>
            </div>
          ))}
          {item.missing.length > 0 && <div style={muted}>To judge it, APEX lacks {item.missing.join('; ')}.</div>}
        </div>
      )}
    </div>
  );
}

// Oracle's kill scores: which projects may be worth pausing, simplifying or retiring. refresh: a
// number that changes when the page's Refresh is pressed
export default function KillScoreSection({ refresh }: { refresh: number }) {
  const [scores, setScores] = useState<KillScores | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let newest = true;
    apiFetch('/api/kill-scores').then(
      (body: KillScores) => {
        if (!newest) return;
        setScores(body);
        setFailed(false);
      },
      (e: unknown) => {
        console.error(e);
        if (newest) setFailed(true);
      },
    );
    return () => { newest = false; };
  }, [refresh]);

  return (
    <section style={{ marginTop: '24px' }}>
      <h2 style={{ fontSize: '16px', fontWeight: '600', margin: '0 0 4px' }}>Kill score</h2>
      <p style={{ ...muted, margin: '0 0 10px' }}>
        How much speaks for stopping a project: 0 is keep going, {scores?.flag_at ?? 50} and up is worth a decision. It only suggests; you decide, on the project&apos;s page.
      </p>
      {failed && (
        <p role="alert" style={{ fontSize: '13px', color: '#EF4444', margin: '0 0 10px' }}>
          Could not load the kill scores{scores ? ': these are from the last load.' : '.'}
        </p>
      )}
      {!scores && !failed && <p style={muted}>Loading...</p>}
      {scores && (
        <>
          <p style={{ fontSize: '13px', margin: '0 0 10px' }}>{killHeadline(scores)}</p>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
            {scores.projects.map(item => <Card key={item.project.id} item={item} />)}
          </div>
          {scores.decided.length > 0 && (
            <p style={{ ...muted, margin: '10px 0 0' }}>Not scored, parked or retired: {scores.decided.map(projectLabel).join(', ')}</p>
          )}
        </>
      )}
    </section>
  );
}
