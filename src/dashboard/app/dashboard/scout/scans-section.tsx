'use client';
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, apiFetch } from '@/lib/api';
import { ago } from '@/lib/findings';
import {
  type Claim, type Place, type Rival, type Scan, type ScanKind, type ScansPage,
  KIND_LABELS, day, failureLines, link, promotion, proof, shownScans, startError, summary,
} from '@/lib/scans';

// How often the page looks for news while a scan is going, and while it knows of none: Telegram and
// the daily job start scans too
const POLL_MS = 15_000;
const IDLE_MS = 60_000;

const button = {
  padding: '6px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'transparent', color: 'var(--text-secondary)', fontSize: '12px', cursor: 'pointer',
} as const;
const field = {
  padding: '7px 10px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'var(--bg-surface)', color: 'var(--text-primary)', fontSize: '12px',
} as const;
const small = { fontSize: '12px', color: 'var(--text-muted)', overflowWrap: 'anywhere' } as const;

function Link({ url, children }: { url: string | null; children: ReactNode }) {
  const to = link(url);
  return to
    ? <a href={to} target="_blank" rel="noopener noreferrer nofollow" style={{ color: 'var(--accent)', overflowWrap: 'anywhere' }}>{children}</a>
    : <span>{children}</span>;
}

// A claim is always what a page says, with the page and the day
function Quote({ label, claim }: { label?: string; claim: Claim }) {
  return (
    <div style={{ fontSize: '13px', color: 'var(--text-secondary)', marginTop: '4px', overflowWrap: 'anywhere' }}>
      {label && <span style={{ color: 'var(--text-muted)' }}>{label} </span>}
      “{claim.quote}” <span style={small}>(<Link url={claim.url}>{claim.page || claim.url}</Link>, {proof(claim)})</span>
    </div>
  );
}

function PlaceRow({ place }: { place: Place }) {
  const said = promotion(place);
  return (
    <li style={{ padding: '10px 0', borderTop: '1px solid var(--border)' }}>
      <div style={{ display: 'flex', gap: '10px', flexWrap: 'wrap', alignItems: 'baseline', fontSize: '14px' }}>
        <strong style={{ fontWeight: 600 }}><Link url={place.url}>{place.name}</Link></strong>
        <span style={small}>{place.kind === 'other' ? 'place' : place.kind}</span>
        <span style={{ fontSize: '12px', color: said.color }}>{said.label}</span>
      </div>
      <Quote claim={place.what} />
      {place.fit && <div style={{ ...small, marginTop: '4px' }}>Why it may fit, in the model&apos;s words: {place.fit}</div>}
      {place.rules && <Quote label="On promotion:" claim={place.rules} />}
    </li>
  );
}

function RivalRow({ rival }: { rival: Rival }) {
  return (
    <li style={{ padding: '10px 0', borderTop: '1px solid var(--border)' }}>
      <div style={{ display: 'flex', gap: '10px', flexWrap: 'wrap', alignItems: 'baseline', fontSize: '14px' }}>
        <strong style={{ fontWeight: 600 }}><Link url={rival.url}>{rival.name}</Link></strong>
        {rival.named_by > 0 && <span style={small}>named by {rival.named_by} site{rival.named_by === 1 ? '' : 's'}</span>}
        {rival.misses > 0 && <span style={{ fontSize: '12px', color: '#F59E0B' }}>its site could not be read this time</span>}
      </div>
      <Quote claim={rival.what ?? rival.named} />
      {rival.price ? <Quote label="Price:" claim={rival.price} /> : <div style={{ ...small, marginTop: '4px' }}>No price found.</div>}
      {rival.offers.map(o => <Quote key={o.quote} label="Offers:" claim={o} />)}
    </li>
  );
}

function ScanCard({ scan }: { scan: Scan }) {
  const [open, setOpen] = useState(false);
  return (
    <div style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '12px 16px', borderLeft: `3px solid ${scan.result === 'good' ? 'var(--accent)' : '#F59E0B'}` }}>
      <button onClick={() => setOpen(o => !o)} aria-expanded={open} style={{ background: 'none', border: 'none', padding: 0, color: 'var(--text-primary)', fontSize: '14px', fontWeight: 500, cursor: 'pointer', textAlign: 'left' }}>
        <span style={{ fontFamily: 'var(--mono)', color: 'var(--accent)' }}>{scan.project}</span> {KIND_LABELS[scan.kind]}
      </button>
      <div style={{ ...small, marginTop: '4px' }}>{summary(scan)} · {ago(scan.written_at)}</div>
      {open && (
        <>
          {scan.changes.length > 0 && (
            <ul style={{ margin: '10px 0', paddingLeft: '18px', fontSize: '13px', color: 'var(--text-secondary)' }}>
              {scan.changes.map((c, n) => (
                <li key={n} style={{ marginBottom: '4px', overflowWrap: 'anywhere' }}>
                  <strong style={{ fontWeight: 600 }}>{c.rival}:</strong> {c.text}{' '}
                  <span style={small}>(<Link url={c.url}>source</Link>, since {day(c.since)})</span>
                </li>
              ))}
            </ul>
          )}
          {scan.notes.length > 0 && (
            <ul style={{ margin: '10px 0', paddingLeft: '18px', fontSize: '12px', color: scan.result === 'good' ? 'var(--text-muted)' : '#F59E0B' }}>
              {scan.notes.map(note => <li key={note} style={{ overflowWrap: 'anywhere' }}>{note}</li>)}
            </ul>
          )}
          <ul style={{ listStyle: 'none', margin: '10px 0 0', padding: 0 }}>
            {scan.places.map(p => <PlaceRow key={p.name} place={p} />)}
            {scan.rivals.map(r => <RivalRow key={r.name} rival={r} />)}
          </ul>
          {scan.also_named.length > 0 && (
            <div style={{ ...small, marginTop: '8px' }}>
              Also named: {scan.also_named.map((n, i) => <span key={n.name}>{i > 0 && ', '}<Link url={n.claim.url}>{n.name}</Link></span>)}
            </div>
          )}
          <div style={{ ...small, marginTop: '10px' }}>
            All that was said about the project: “{scan.about}” Searched for: {scan.searches.join('; ')}.
            {' '}{scan.pages_read} pages read, by {scan.models.join(' and ') || 'no model'}{scan.private ? ', on this PC only' : ''}.
          </div>
        </>
      )}
    </div>
  );
}

export function ScansSection({ project }: { project: string }) {
  const [page, setPage] = useState<ScansPage | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null); // gone once a later load works
  const [chosen, setChosen] = useState('');
  const [starting, setStarting] = useState(false);

  // Only the newest load's answer is used
  const newest = useRef(0);
  const load = useCallback(() => {
    const id = ++newest.current;
    return apiFetch('/api/scout/scans').then((data: ScansPage) => {
      if (id !== newest.current) return;
      setPage(data);
      setLoadError(null);
    }, (e: unknown) => {
      console.error(e);
      if (id === newest.current) setLoadError('Could not load the scans.');
    });
  }, []);
  useEffect(() => { load(); }, [load]);

  const going = page?.going ?? null;
  const every = going ? POLL_MS : IDLE_MS;
  useEffect(() => {
    // A tab in the background asks nothing, and catches up when it is looked at
    const look = () => { if (!document.hidden) load(); };
    const timer = setInterval(look, every);
    document.addEventListener('visibilitychange', look);
    return () => { clearInterval(timer); document.removeEventListener('visibilitychange', look); };
  }, [every, load]);

  const start = async (kind: ScanKind) => {
    setStarting(true);
    setError(null);
    try {
      const going: ScansPage['going'] = await apiFetch('/api/scout/scans', { method: 'POST', body: JSON.stringify({ project: key, kind }) });
      // From the answer, so that the page follows it even if the load below fails. A load from before is too old
      newest.current++;
      setPage(now => now && { ...now, going });
    } catch (e) {
      console.error(e);
      setError(startError(e instanceof ApiError ? e.status : null, e instanceof ApiError ? e.detail : null));
    }
    await load();
    setStarting(false);
  };

  if (!page) return loadError ? <p role="alert" style={{ fontSize: '13px', color: '#EF4444' }}>{loadError}</p> : null;
  const ready = page.projects.filter(p => !p.why_not);
  const key = ready.some(p => p.key === chosen) ? chosen : ready.some(p => p.key === project) ? project : ready[0]?.key ?? '';
  const shown = shownScans(page, project);
  const refused = page.projects.filter(p => p.why_not && (project === 'all' || p.key === project));
  return (
    <section aria-label="Scans of the live projects" style={{ marginBottom: '28px' }}>
      <h2 style={{ fontSize: '16px', fontWeight: 600, margin: '0 0 4px' }}>Scans of the live projects</h2>
      <p style={{ ...small, margin: '0 0 12px' }}>
        Where a project&apos;s audience is, and what its competitors do. Scout only reads public pages: it lists, posts and writes nowhere.
        {' '}{page.on ? `Each is done again every ${page.every_days} days by itself.` : 'They are done only when asked (SCOUT_SCANS is off).'}
      </p>
      {ready.length > 0 && (
        <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap', alignItems: 'center', marginBottom: '12px' }}>
          <select value={key} onChange={e => setChosen(e.target.value)} aria-label="Project to scan" style={{ ...field, maxWidth: '100%' }}>
            {ready.map(p => <option key={p.key} value={p.key}>{p.key} · {p.name}</option>)}
          </select>
          <button style={button} disabled={starting || !!going} onClick={() => start('growth')}>Look for places</button>
          <button style={button} disabled={starting || !!going} onClick={() => start('competitors')}>Look at competitors</button>
          {going && <span role="status" style={small}>Looking at {going.project} now ({going.kind}). This takes some minutes.</span>}
        </div>
      )}
      {[error, loadError].filter(Boolean).map(m => <p key={m} role="alert" style={{ fontSize: '13px', color: '#EF4444' }}>{m}</p>)}
      {failureLines(page, project).map(line => <p key={line} style={{ fontSize: '12px', color: '#F59E0B', margin: '0 0 8px', overflowWrap: 'anywhere' }}>{line}</p>)}
      {refused.map(p => <p key={p.key} style={{ ...small, margin: '0 0 8px' }}>{p.key} can&apos;t be scanned: {p.why_not}.</p>)}
      {shown.length === 0
        ? <p style={small}>{page.projects.length === 0 ? 'No project is live yet.' : 'No scan yet.'}</p>
        : <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>{shown.map(s => <ScanCard key={s.id} scan={s} />)}</div>}
    </section>
  );
}
