'use client';
import { type CSSProperties, useState } from 'react';
import Link from 'next/link';
import { ApiError, apiFetch } from '@/lib/api';
import { type IdeaGate, type Step, STEP_LABELS, gateColor, gateError, pullRequest, startedNote } from '@/lib/idea-gates';

const muted: CSSProperties = { fontSize: '12px', color: 'var(--text-muted)' };

const link: CSSProperties = {
  background: 'none', border: 'none', padding: 0, cursor: 'pointer', color: 'var(--accent)', fontSize: '12px',
};

// Where an open idea stands, and the steps that belong to no other section: keep it for later, drop it, pick
// it up again, or ask for its first build. onStep: called after one, so that the page loads again
export default function GateSection({ gate, onStep }: { gate: IdeaGate; onStep: () => void }) {
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const take = async (step: Step) => {
    setBusy(true);
    setProblem(null);
    setNotice(null);
    try {
      if (step === 'start') {
        setNotice(startedNote(await apiFetch(`/api/idea-gates/${gate.idea_id}/start`, { method: 'POST', body: '{}' })));
      } else {
        await apiFetch(`/api/idea-gates/${gate.idea_id}/move`, { method: 'POST', body: JSON.stringify({ to: step }) });
      }
    } catch (e) {
      console.error(e);
      setProblem(gateError(e instanceof ApiError ? e.status : null, e instanceof ApiError ? e.detail : null));
    } finally {
      setBusy(false);
      onStep(); // also after a refusal: the idea isn't where the page had it
    }
  };

  // The request itself says what to do from here on. Kept, the notice would come back once it is approved
  if (notice && gate.request) setNotice(null);

  const pr = pullRequest(gate);
  return (
    <div style={{ borderTop: '1px solid var(--border)', paddingTop: '10px', marginBottom: '10px' }}>
      <div style={{ display: 'flex', gap: '12px', alignItems: 'baseline', flexWrap: 'wrap' }}>
        <span style={{ fontSize: '12px', fontWeight: '600' }}>Where it stands</span>
        <span style={{ fontSize: '12px', color: gateColor(gate), overflowWrap: 'anywhere' }}>{gate.now}</span>
        {gate.request && <Link href="/dashboard/approvals" style={{ ...link, textDecoration: 'none' }}>Open Approvals</Link>}
        {pr && <a href={pr} target="_blank" rel="noreferrer" style={link}>Pull request</a>}
        <span style={{ flex: 1 }} />
        {gate.can.map(step => (
          <button
            key={step}
            onClick={() => take(step)}
            disabled={busy}
            style={step === 'drop' || step === 'backlog' ? { ...link, color: 'var(--text-muted)' } : link}
          >{STEP_LABELS[step]}</button>
        ))}
      </div>
      {gate.next && <div style={{ ...muted, marginTop: '4px', overflowWrap: 'anywhere' }}>{`Next: ${gate.next}`}</div>}
      {notice && <div role="status" style={{ ...muted, marginTop: '4px' }}>{notice}</div>}
      {problem && <div role="alert" style={{ fontSize: '12px', color: '#EF4444', marginTop: '4px', overflowWrap: 'anywhere' }}>{problem}</div>}
    </div>
  );
}
