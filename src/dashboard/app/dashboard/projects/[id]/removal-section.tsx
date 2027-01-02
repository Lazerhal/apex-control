'use client';
import { type CSSProperties, useEffect, useState } from 'react';
import Link from 'next/link';
import { ApiError, apiFetch } from '@/lib/api';
import { type Removal, removalError, removalNote } from '@/lib/removals';

const text: CSSProperties = { fontSize: '13px', color: 'var(--text-secondary)', lineHeight: '1.6', margin: 0 };

const button: CSSProperties = {
  padding: '8px 14px', borderRadius: '8px', border: '1px solid var(--border-bright)', background: 'none',
  color: 'var(--text-primary)', fontSize: '13px', cursor: 'pointer',
};

// How often a request that isn't carried out is looked at again
const WAITING_MS = 15_000;

// The end of a project's page: take it out of APEX. It shows what that would do before anything is asked
export default function RemovalSection({ projectId, stage }: { projectId: string; stage: string }) {
  const [removal, setRemoval] = useState<Removal | null>(null);
  const [failed, setFailed] = useState(false);
  const [gone, setGone] = useState(false);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [looks, setLooks] = useState(0);

  useEffect(() => {
    let newest = true;
    apiFetch(`/api/projects/${projectId}/removal`).then(
      (loaded: Removal) => {
        if (!newest) return;
        setRemoval(loaded);
        setFailed(false);
      },
      (e: unknown) => {
        if (!newest) return;
        if (e instanceof ApiError && e.status === 404) {
          setGone(true); // carried out while the page was open
          setFailed(false);
          return;
        }
        console.error(e);
        setFailed(true);
      },
    );
    return () => { newest = false; };
  }, [projectId, looks]);

  const waiting = !!removal?.request && !gone;
  useEffect(() => {
    if (!waiting) return;
    const timer = setInterval(() => setLooks(n => n + 1), WAITING_MS);
    return () => clearInterval(timer);
  }, [waiting]);

  const show = () => {
    setOpen(true);
    setLooks(n => n + 1); // as it is now, not when the page was opened
  };

  const ask = async () => {
    setBusy(true);
    setProblem(null);
    try {
      await apiFetch(`/api/projects/${projectId}/removal`, { method: 'POST' });
      setOpen(false);
    } catch (e) {
      console.error(e);
      setProblem(removalError(e instanceof ApiError ? e.status : null, e instanceof ApiError ? e.detail : null));
    } finally {
      setBusy(false);
      setLooks(n => n + 1);
    }
  };

  const note = removal && removalNote(removal);
  return (
    <section aria-labelledby="removal" style={{ marginTop: '36px', paddingTop: '20px', borderTop: '1px solid var(--border)' }}>
      <h2 id="removal" style={{ fontSize: '13px', fontWeight: '600', color: 'var(--text-secondary)', margin: '0 0 12px', textTransform: 'uppercase', letterSpacing: '0.05em' }}>Remove from APEX</h2>
      {gone ? (
        <p role="status" style={text}>This project is out of APEX. <Link href="/dashboard/projects" style={{ color: 'var(--accent)' }}>Removed projects</Link> on the Projects page brings it back.</p>
      ) : note ? (
        <>
          <p role="status" style={text}>{note} {!removal?.request?.approved && <Link href="/dashboard/approvals" style={{ color: 'var(--accent)' }}>Open Approvals</Link>}</p>
          <details style={{ marginTop: '8px' }}>
            <summary style={{ fontSize: '12px', color: 'var(--text-muted)', cursor: 'pointer' }}>What it does</summary>
            <p style={{ ...text, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', marginTop: '8px' }}>{removal?.description}</p>
          </details>
        </>
      ) : (
        <>
          <p style={text}>
            The project leaves every page, list and count. Its data is kept, its folder and its GitHub repo stay as they are, and you can bring it back.
            {stage !== 'parked' && ' To only set it aside, pick the stage parked at the top instead: it stays on the Projects page, and its costs in the totals.'}
          </p>
          {!open && <button onClick={show} style={{ ...button, marginTop: '12px' }}>Remove this project…</button>}
          {open && !removal && (
            <div style={{ display: 'flex', gap: '10px', alignItems: 'center', marginTop: '12px' }}>
              {!failed && <span role="status" style={text}>Loading what it would do…</span>}
              <button onClick={() => setOpen(false)} style={{ ...button, border: 'none', color: 'var(--text-muted)' }}>Close</button>
            </div>
          )}
          {open && removal && (
            <div style={{ marginTop: '12px', padding: '16px', borderRadius: '10px', background: 'var(--bg-surface)', border: '1px solid var(--border)' }}>
              <p style={{ ...text, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{removal.description}</p>
              {removal.why_not && <p role="alert" style={{ ...text, color: '#F59E0B', marginTop: '12px' }}>It can’t be removed now. {removal.why_not}.</p>}
              <div style={{ display: 'flex', gap: '10px', alignItems: 'center', flexWrap: 'wrap', marginTop: '14px' }}>
                {!removal.why_not && <button onClick={ask} disabled={busy} style={button}>Ask to remove it</button>}
                <button onClick={() => { setOpen(false); setProblem(null); }} disabled={busy} style={{ ...button, border: 'none', color: 'var(--text-muted)' }}>Close</button>
                {!removal.why_not && <span style={{ fontSize: '12px', color: 'var(--text-muted)' }}>Nothing changes before you approve it and confirm the code.</span>}
              </div>
            </div>
          )}
        </>
      )}
      {failed && <p role="alert" style={{ ...text, color: '#EF4444', marginTop: '8px' }}>Could not load what a removal would do. Refresh the page.</p>}
      {problem && <p role="alert" style={{ ...text, color: '#EF4444', marginTop: '8px', overflowWrap: 'anywhere' }}>{problem}</p>}
    </section>
  );
}
