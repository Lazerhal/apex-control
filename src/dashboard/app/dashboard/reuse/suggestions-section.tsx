'use client';
import { useState } from 'react';
import { useRouter } from 'next/navigation';
import { ApiError, apiFetch } from '@/lib/api';
import { type Finding, SEVERITY_COLORS, ago, markError, markPath, projectLabel, statusOf } from '@/lib/findings';
import { EFFORT_WORDS, evidenceOf, reasonsOf } from '@/lib/reuse';

const link = {
  background: 'none', border: 'none', padding: 0, color: 'var(--accent)', fontSize: '12px', cursor: 'pointer',
} as const;

const button = {
  padding: '6px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'transparent', color: 'var(--text-secondary)', fontSize: '12px', cursor: 'pointer',
  flexShrink: 0,
} as const;

// What one project has that would help another. reload: the page's, after a mark
export default function SuggestionsSection({ suggestions, reload }: {
  suggestions: Finding[];
  reload: () => Promise<void>;
}) {
  const router = useRouter();
  const [open, setOpen] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Dismissing is for good, so the last one can be taken back
  const [dismissed, setDismissed] = useState<Finding | null>(null);

  const mark = async (finding: Finding, status: string) => {
    setBusy(true);
    setError(null);
    try {
      await apiFetch(markPath(finding), { method: 'PATCH', body: JSON.stringify({ status }) });
      setDismissed(status === 'rejected' ? finding : null);
    } catch (e) {
      console.error(e);
      setError(markError(finding.title, e instanceof ApiError ? e.status : null));
    }
    await reload();
    setBusy(false);
  };

  if (suggestions.length === 0 && !dismissed && !error) return null;
  return (
    <section aria-labelledby="suggestions-title" style={{ marginBottom: '28px' }}>
      <h2 id="suggestions-title" style={{ fontSize: '17px', fontWeight: '700', margin: '0 0 4px' }}>
        Suggestions{suggestions.length > 0 && <span style={{ fontWeight: '400', color: 'var(--text-muted)' }}> {suggestions.length}</span>}
      </h2>
      <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '0 0 10px' }}>What Oracle found in one project that would help another</p>
      {error && <div role="alert" style={{ marginBottom: '8px', color: '#EF4444', fontSize: '13px' }}>{error}</div>}
      {dismissed && (
        <div role="status" style={{ marginBottom: '8px', fontSize: '12px', color: 'var(--text-muted)' }}>
          Dismissed &ldquo;{dismissed.title}&rdquo;. It won&apos;t be suggested again.{' '}
          <button disabled={busy} onClick={() => mark(dismissed, statusOf(dismissed))} style={link}>Undo</button>
        </div>
      )}
      <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
        {suggestions.map(s => {
          const expanded = open === s.id;
          // The first says it in short; the rest is there once it is open
          const reasons = reasonsOf(s).slice(0, expanded ? undefined : 1);
          return (
            <div key={s.id} style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '10px 16px', borderLeft: `3px solid ${SEVERITY_COLORS[s.severity] || '#6B7280'}` }}>
              <div style={{ display: 'flex', alignItems: 'flex-start', gap: '8px 12px', flexWrap: 'wrap' }}>
                <div style={{ flex: '1 1 240px', minWidth: 0 }}>
                  <button
                    onClick={() => setOpen(expanded ? null : s.id)}
                    aria-expanded={expanded}
                    style={{ ...link, color: 'var(--text-primary)', fontSize: '13px', fontWeight: '500', textAlign: 'left', marginBottom: '3px' }}
                  >{s.title}</button>
                  {reasons.map(reason => (
                    <div key={reason} style={{ fontSize: '12px', color: 'var(--text-secondary)', marginBottom: '4px', overflowWrap: 'anywhere' }}>{reason}</div>
                  ))}
                  {expanded && (
                    <div style={{ margin: '8px 0', fontSize: '12px', color: 'var(--text-secondary)', overflowWrap: 'anywhere' }}>
                      <ul style={{ margin: '0 0 8px', paddingLeft: '18px', lineHeight: 1.6 }}>
                        {evidenceOf(s).map(line => <li key={line}>{line}</li>)}
                      </ul>
                      {s.suggested_action}
                    </div>
                  )}
                  <div style={{ display: 'flex', gap: '10px', fontSize: '12px', color: 'var(--text-muted)', flexWrap: 'wrap' }}>
                    <span style={{ fontFamily: 'var(--mono)', color: 'var(--accent)' }}>{projectLabel(s.project)}</span>
                    {s.estimated_effort && <span>{EFFORT_WORDS[s.estimated_effort] ?? s.estimated_effort}</span>}
                    {statusOf(s) !== 'new' && <span>{statusOf(s)}</span>}
                    <span>{ago(s.generated_at ?? s.created_at)}</span>
                    <button onClick={() => setOpen(expanded ? null : s.id)} style={link}>{expanded ? 'Less' : 'Details'}</button>
                    <button onClick={() => router.push('/dashboard/findings')} style={link}>Mark on Findings</button>
                  </div>
                </div>
                <button style={{ ...button, cursor: busy ? 'wait' : 'pointer' }} disabled={busy} onClick={() => mark(s, 'rejected')}>Dismiss</button>
              </div>
            </div>
          );
        })}
      </div>
    </section>
  );
}
