'use client';
import { useCallback, useEffect, useRef, useState } from 'react';
import { apiFetch } from '@/lib/api';
import {
  REVIEWS_SHOWN,
  type ReviewSentence,
  type WeeklyReview,
  numberText,
  reviewDays,
  reviewSource,
  reviewSpan,
} from '@/lib/reports';

const muted = { fontSize: '12px', color: 'var(--text-muted)' } as const;
const title = { fontSize: '13px', fontWeight: '600', margin: '14px 0 4px' } as const;

// The facts a sentence is from, under it
function From({ facts }: { facts: string[] }) {
  return <>{facts.map((f, n) => <div key={n} style={{ ...muted, overflowWrap: 'anywhere' }}>{f}</div>)}</>;
}

// Sentences of one kind, each with its facts
function Sentences({ items }: { items: ReviewSentence[] }) {
  return (
    <ul style={{ margin: 0, paddingLeft: '18px', fontSize: '13px' }}>
      {items.map((s, n) => (
        <li key={n} style={{ margin: '4px 0', overflowWrap: 'anywhere' }}>
          {s.text}
          <From facts={s.facts} />
        </li>
      ))}
    </ul>
  );
}

// Oracle's written weekly review (src/weekly_review.py), the newest one or an earlier one
// loadedAt: when the page's report was worked out; a new one (Refresh) reads the reviews again too
export default function ReviewSection({ loadedAt }: { loadedAt: string | undefined }) {
  const [reviews, setReviews] = useState<WeeklyReview[] | null>(null);
  const [error, setError] = useState(false);
  const [picked, setPicked] = useState<string | null>(null);

  const latestLoad = useRef(0);
  const load = useCallback((): Promise<void> => {
    const id = ++latestLoad.current;
    return apiFetch(`/api/weekly/reviews?limit=${REVIEWS_SHOWN}`).then(
      (body: WeeklyReview[]) => {
        if (id !== latestLoad.current) return;
        setReviews(body);
        setError(false);
      },
      (e: unknown) => {
        if (id !== latestLoad.current) return;
        console.error(e);
        setError(true);
      },
    );
  }, []);

  useEffect(() => { load(); }, [load, loadedAt]);

  const review = reviews?.find(r => r.id === picked) ?? reviews?.[0];
  const days = review ? reviewDays(review) : 7;
  return (
    <section aria-labelledby="weekly-review" style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '14px 16px', marginBottom: '20px' }}>
      <div style={{ display: 'flex', gap: '12px', alignItems: 'baseline', flexWrap: 'wrap' }}>
        <h2 id="weekly-review" style={{ flex: 1, fontSize: '13px', fontWeight: '600', margin: 0, textTransform: 'uppercase', letterSpacing: '0.05em', color: 'var(--text-secondary)' }}>
          Oracle&apos;s weekly review
        </h2>
        {reviews && review && (reviews.length > 1 ? (
          <select aria-label="Week" value={review.id} onChange={e => setPicked(e.target.value)}
            style={{ background: 'var(--bg-surface)', color: 'var(--text-primary)', border: '1px solid var(--border-bright)', borderRadius: '7px', padding: '4px 8px', fontSize: '12px' }}>
            {reviews.map(r => <option key={r.id} value={r.id}>{reviewSpan(r)}</option>)}
          </select>
        ) : <span style={muted}>{reviewSpan(review)}</span>)}
      </div>

      {error && (
        <div role="alert" style={{ marginTop: '10px', fontSize: '13px', color: '#EF4444' }}>
          Could not load the weekly review.{' '}
          <button onClick={() => load()} style={{ background: 'none', border: 'none', padding: 0, color: 'var(--accent)', fontSize: '13px', cursor: 'pointer' }}>Try again</button>
        </div>
      )}
      {!error && reviews === null && <p style={{ ...muted, margin: '10px 0 0' }}>Loading...</p>}
      {!error && reviews?.length === 0 && (
        <p style={{ ...muted, margin: '10px 0 0' }}>None yet. Oracle writes one every Monday at 7:15 and sends it to Telegram too.</p>
      )}

      {review && (
        <>
          {days > 7 && <p style={{ ...muted, margin: '10px 0 0' }}>It covers {days} days, since the one before it was more than a week ago.</p>}
          <p style={{ fontSize: '15px', margin: '10px 0 0', overflowWrap: 'anywhere' }}>{review.headline.text}</p>
          <From facts={review.headline.facts} />
          {review.points.length > 0 && <><h3 style={title}>{days > 7 ? `Those ${days} days` : 'That week'}</h3><Sentences items={review.points} /></>}
          {review.plan.length > 0 && <><h3 style={title}>The week after</h3><Sentences items={review.plan} /></>}

          <h3 style={title}>In numbers</h3>
          <div style={{ display: 'flex', gap: '6px 16px', flexWrap: 'wrap', fontSize: '13px' }}>
            {review.numbers.map(n => (
              <span key={n.label}>
                {n.label} <span style={{ fontFamily: 'var(--mono)' }}>{numberText(n.now, n.unit)}</span>
                {n.before !== null && <span style={muted}> ({numberText(n.before, n.unit)} the {days > 7 ? `${days} days` : 'week'} before)</span>}
              </span>
            ))}
          </div>

          {review.parts.length > 0 && (
            <details style={{ marginTop: '12px', fontSize: '13px' }}>
              <summary style={{ cursor: 'pointer', color: 'var(--text-secondary)' }}>The facts it was written from</summary>
              {review.parts.map(part => (
                <div key={part.title}>
                  <h4 style={title}>{part.title} ({part.total})</h4>
                  <ul style={{ margin: 0, paddingLeft: '18px' }}>
                    {part.lines.map((line, n) => <li key={n} style={{ overflowWrap: 'anywhere' }}>{line}</li>)}
                  </ul>
                  {part.total > part.lines.length && <div style={muted}>and {part.total - part.lines.length} more</div>}
                </div>
              ))}
            </details>
          )}
          {review.unread.length > 0 && (
            <p style={{ ...muted, margin: '10px 0 0' }}>Could not be read, so it is missing here: {review.unread.join(', ')}</p>
          )}
          <p style={{ ...muted, margin: '10px 0 0' }}>{reviewSource(review)}</p>
        </>
      )}
    </section>
  );
}
