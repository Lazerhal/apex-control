'use client';
import { type CSSProperties, useEffect, useRef, useState } from 'react';
import { apiFetch } from '@/lib/api';
import {
  type DailyList,
  SEVERITY_COLORS,
  STATUS_COLORS,
  dailySkipped,
  dailyTitle,
  isClosed,
  projectLabel,
  proofLabel,
} from '@/lib/findings';

const muted: CSSProperties = { fontSize: '12px', color: 'var(--text-muted)' };

// Oracle's daily look across everything APEX stores: what is worth doing today, why, on what evidence
// and how old that is. Findings are marked in the list below it.
// loads: how often the page has loaded its list, also when that failed. After each one (Refresh, a mark)
// a status here may have changed, or this list can be read again
export default function DailySection({ loads }: { loads: number }) {
  const [list, setList] = useState<DailyList | null>(null);
  const [failed, setFailed] = useState(false);
  // Only the newest load's answer is used, so a slow older one never overwrites it
  const latestLoad = useRef(0);
  useEffect(() => {
    const id = ++latestLoad.current;
    apiFetch('/api/findings/daily').then(
      (data: DailyList | null) => {
        if (id !== latestLoad.current) return;
        setList(data);
        setFailed(false);
      },
      (e: unknown) => {
        console.error(e);
        if (id === latestLoad.current) setFailed(true);
      },
    );
  }, [loads]);

  if (!list && !failed) return null; // loading, or before the first list
  const skipped = list ? dailySkipped(list) : { unread: [], notSetUp: [] };

  return (
    <section aria-label="Oracle's daily findings" style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '16px 18px', marginBottom: '20px' }}>
      <h2 style={{ fontSize: '15px', fontWeight: '600', margin: '0 0 4px' }}>{list ? dailyTitle(list) : "Today's findings"}</h2>
      {failed && (
        <p role="alert" style={{ ...muted, color: '#EF4444', margin: '0 0 8px' }}>
          Could not load the daily findings{list ? ', so these may be out of date' : ''}. Refresh tries again.
        </p>
      )}
      {list && list.picks.length === 0 && (
        <p style={{ ...muted, margin: 0 }}>
          Nothing new to look at{list.still_open > 0 ? `; ${list.still_open} still open below` : ''}.
        </p>
      )}
      {list && list.picks.length > 0 && (
        <ol style={{ margin: 0, padding: 0, listStyle: 'none' }}>
          {list.picks.map(p => (
            <li key={p.finding_id} style={{ padding: '12px 0', borderTop: '1px solid var(--border)', opacity: isClosed(p) ? 0.6 : 1 }}>
              <div style={{ display: 'flex', gap: '10px', flexWrap: 'wrap', alignItems: 'baseline' }}>
                <span style={{ fontSize: '14px', fontWeight: '500', overflowWrap: 'anywhere', textDecoration: isClosed(p) ? 'line-through' : 'none' }}>{p.title}</span>
                <span style={{ ...muted, fontFamily: 'var(--mono)' }}>{projectLabel(p.project)}</span>
                <span style={{ ...muted, color: SEVERITY_COLORS[p.severity] || 'var(--text-muted)' }}>{p.severity}</span>
                <span style={{ ...muted, color: STATUS_COLORS[p.status] || 'var(--text-muted)' }}>{p.status}</span>
              </div>
              <p style={{ fontSize: '13px', color: 'var(--text-secondary)', margin: '4px 0', overflowWrap: 'anywhere' }}>{p.said ?? p.why}</p>
              {p.evidence.length > 0 && (
                <ul style={{ ...muted, margin: '4px 0', paddingLeft: '18px' }}>
                  {p.evidence.map((e, n) => (
                    <li key={n} style={{ overflowWrap: 'anywhere' }}>{e.text} ({proofLabel(e)})</li>
                  ))}
                </ul>
              )}
              {p.step && (
                <p style={{ fontSize: '13px', margin: '4px 0 0', overflowWrap: 'anywhere' }}><strong>Next:</strong> {p.step}</p>
              )}
            </li>
          ))}
        </ol>
      )}
      {skipped.unread.length > 0 && (
        <p style={{ ...muted, margin: '10px 0 0', color: '#F59E0B' }}>Not looked at: {skipped.unread.join('; ')}.</p>
      )}
      {skipped.notSetUp.length > 0 && (
        <details style={{ ...muted, marginTop: '8px' }}>
          <summary style={{ cursor: 'pointer' }}>Not set up ({skipped.notSetUp.length})</summary>
          <ul style={{ margin: '4px 0 0', paddingLeft: '18px' }}>
            {skipped.notSetUp.map(line => <li key={line}>{line}</li>)}
          </ul>
        </details>
      )}
      {list?.model && list.picks.some(p => p.said) && (
        <p style={{ ...muted, margin: '10px 0 0' }}>
          Why each matters is in the words of the local model ({list.model}), checked against the evidence.
        </p>
      )}
    </section>
  );
}
