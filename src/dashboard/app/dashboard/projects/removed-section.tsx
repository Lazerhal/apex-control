'use client';
import { useEffect, useState } from 'react';
import { ApiError, apiFetch } from '@/lib/api';
import { type RemovedProject, type Restored, removalError, removedLine, restoredNote } from '@/lib/removals';

// The projects that are out of APEX, each with the way back. Nothing is shown while there is none.
// onRestored: the list above may be out of date
export default function RemovedSection({ onRestored }: { onRestored: () => void }) {
  const [removed, setRemoved] = useState<RemovedProject[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [looks, setLooks] = useState(0);

  useEffect(() => {
    let newest = true;
    apiFetch('/api/projects/removed').then(
      (loaded: RemovedProject[]) => {
        if (!newest) return;
        setRemoved(loaded);
        setFailed(false);
      },
      (e: unknown) => {
        console.error(e);
        if (newest) setFailed(true);
      },
    );
    return () => { newest = false; };
  }, [looks]);

  const restore = async (project: RemovedProject) => {
    setBusy(true);
    setNotice(null);
    setProblem(null);
    try {
      const back: Restored = await apiFetch(`/api/projects/${project.id}/restore`, { method: 'POST' });
      setNotice(restoredNote(back));
    } catch (e) {
      console.error(e);
      setProblem(removalError(e instanceof ApiError ? e.status : null, e instanceof ApiError ? e.detail : null));
    } finally {
      setBusy(false);
      setLooks(n => n + 1);
      onRestored(); // when it was refused too: it may be back already
    }
  };

  if (!removed?.length && !notice && !failed && !problem) return null;
  return (
    <section aria-labelledby="removed" style={{ marginTop: '36px' }}>
      <h2 id="removed" style={{ fontSize: '15px', fontWeight: '600', margin: '0 0 4px' }}>Removed projects</h2>
      <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '0 0 12px' }}>Out of APEX, with everything kept.</p>
      {removed?.map(project => (
        <div key={project.id} style={{ display: 'flex', gap: '14px', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', padding: '12px 0', borderTop: '1px solid var(--border)' }}>
          <div style={{ flex: '1 1 220px', minWidth: 0, overflowWrap: 'anywhere' }}>
            <div style={{ fontSize: '13px', fontWeight: '600' }}>{project.name}{project.key && <span style={{ fontFamily: 'var(--mono)', fontWeight: '400', color: 'var(--text-muted)' }}> {project.key}</span>}</div>
            <div style={{ fontSize: '12px', color: 'var(--text-muted)', marginTop: '2px' }}>{removedLine(project)}</div>
            {project.in_the_way && <div style={{ fontSize: '12px', color: '#F59E0B', marginTop: '2px' }}>It can’t come back now: {project.in_the_way}.</div>}
          </div>
          <button onClick={() => restore(project)} disabled={busy || !!project.in_the_way} aria-label={`Bring back ${project.name}`}
            style={{ padding: '7px 14px', borderRadius: '8px', border: '1px solid var(--border-bright)', background: 'none', color: project.in_the_way ? 'var(--text-muted)' : 'var(--text-primary)', fontSize: '12px', cursor: project.in_the_way ? 'default' : 'pointer' }}>
            Bring back
          </button>
        </div>
      ))}
      {notice && <p role="status" style={{ fontSize: '12px', color: 'var(--text-secondary)', margin: '10px 0 0' }}>{notice}</p>}
      {failed && <p role="alert" style={{ fontSize: '12px', color: '#EF4444', margin: '10px 0 0' }}>Could not load the removed projects.</p>}
      {problem && <p role="alert" style={{ fontSize: '12px', color: '#EF4444', margin: '10px 0 0', overflowWrap: 'anywhere' }}>{problem}</p>}
    </section>
  );
}
