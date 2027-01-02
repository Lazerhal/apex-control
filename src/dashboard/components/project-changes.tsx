'use client';
import { useEffect, useState } from 'react';
import { apiFetch } from '@/lib/api';
import { CHANGES_DAYS, CHANGES_SHOWN, changeFacts, changeLink, changeName, type ProjectChange } from '@/lib/changes';

// What was merged into the project lately, on its own page. Shows nothing while there is nothing
export function ProjectChanges({ projectId, repo }: { projectId: string; repo?: string | null }) {
  const [changes, setChanges] = useState<ProjectChange[]>([]);
  const [failed, setFailed] = useState(false);
  const [all, setAll] = useState(false);

  useEffect(() => {
    let current = true;
    apiFetch(`/api/projects/${projectId}/changes?days=${CHANGES_DAYS}`)
      .then((found: ProjectChange[]) => { if (current) { setChanges(found); setFailed(false); } })
      .catch(e => { console.error(e); if (current) setFailed(true); });
    return () => { current = false; };
  }, [projectId]);

  if (!failed && changes.length === 0) return null;
  const shown = all ? changes : changes.slice(0, CHANGES_SHOWN);

  return (
    <div style={{ marginBottom: '28px' }}>
      <h2 style={{ fontSize: '13px', fontWeight: '600', color: 'var(--text-secondary)', margin: '0 0 4px', textTransform: 'uppercase', letterSpacing: '0.05em' }}>What was merged</h2>
      <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '0 0 12px' }}>
        The last {CHANGES_DAYS} days, summed up overnight by the local model from the diffs. It can be wrong.
      </p>
      {failed && <p role="alert" style={{ fontSize: '13px', color: '#EF4444', margin: '0 0 12px' }}>Could not load what was merged.</p>}
      <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
        {shown.map(change => {
          const link = changeLink(repo, change);
          return (
            <div key={change.commit} style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '8px', padding: '14px 16px' }}>
              <div style={{ display: 'flex', gap: '10px', alignItems: 'baseline' }}>
                {link
                  ? <a href={link} target="_blank" rel="noopener noreferrer" title={change.title} style={{ fontSize: '12px', fontFamily: 'var(--mono)', color: 'var(--accent)', textDecoration: 'none' }}>{changeName(change)}</a>
                  : <span title={change.title} style={{ fontSize: '12px', fontFamily: 'var(--mono)', color: 'var(--text-muted)' }}>{changeName(change)}</span>}
                <span style={{ flex: 1, minWidth: 0, fontSize: '13px', fontWeight: '500' }}>{change.headline}</span>
                <span style={{ fontSize: '11px', color: 'var(--text-muted)', whiteSpace: 'nowrap' }}>{new Date(change.merged_at).toLocaleDateString()}</span>
              </div>
              {change.points.length > 0 && (
                <ul style={{ margin: '8px 0 0', paddingLeft: '18px', listStyle: 'disc', fontSize: '13px', color: 'var(--text-secondary)', lineHeight: '1.6' }}>
                  {change.points.map((point, i) => <li key={i}>{point}</li>)}
                </ul>
              )}
              <div style={{ fontSize: '11px', color: 'var(--text-muted)', marginTop: '8px' }}>{changeFacts(change)}</div>
            </div>
          );
        })}
      </div>
      {changes.length > CHANGES_SHOWN && (
        <button onClick={() => setAll(!all)} style={{ marginTop: '10px', background: 'none', border: 'none', color: 'var(--accent)', fontSize: '12px', cursor: 'pointer', padding: 0 }}>
          {all ? 'Show fewer' : `Show all ${changes.length}`}
        </button>
      )}
    </div>
  );
}
