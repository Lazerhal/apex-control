'use client';
import { type CSSProperties, useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, apiFetch } from '@/lib/api';
import { ago } from '@/lib/approvals';
import type { VentureDraft } from '@/lib/ventures';
import {
  type Shop,
  type ShopAsk,
  type ShopFacts,
  type ShopJob,
  ASK_KINDS,
  FACT_FIELDS,
  NO_ASK,
  NO_FACTS,
  askBody,
  askError,
  factsBody,
  factsError,
  followable,
  shopError,
  typed,
} from '@/lib/venture-shop';

// While a draft is being written, it is looked for this often
const WRITING_MS = 5_000;

const muted: CSSProperties = { fontSize: '12px', color: 'var(--text-muted)' };
const button: CSSProperties = {
  padding: '6px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'transparent', color: 'var(--text-secondary)', fontSize: '12px', cursor: 'pointer',
};
const good: CSSProperties = { ...button, borderColor: '#10B98180', color: '#10B981' };
const field: CSSProperties = {
  width: '100%', boxSizing: 'border-box', padding: '8px 10px', borderRadius: '7px', marginTop: '4px',
  border: '1px solid var(--border-bright)', background: 'var(--bg-base)', color: 'var(--text-primary)',
  fontSize: '13px', fontFamily: 'inherit', resize: 'vertical',
};
const label: CSSProperties = { display: 'block', fontSize: '12px', color: 'var(--text-secondary)' };
const red: CSSProperties = { fontSize: '12px', color: '#EF4444', overflowWrap: 'anywhere' };

// The machine shop: what the drafts may say about it, and asking for one. onDraft: one may have come
export function ShopDesk({ drafts, onDraft }: { drafts: VentureDraft[]; onDraft: () => void }) {
  const [shop, setShop] = useState<Shop | null>(null);
  const [problem, setProblem] = useState<string | null>(null); // of something he did
  const [unread, setUnread] = useState<string | null>(null);   // why the last look gave nothing
  const [facts, setFacts] = useState<ShopFacts | null>(null); // while he edits them
  const [ask, setAsk] = useState<ShopAsk>(NO_ASK);
  const [busy, setBusy] = useState(false);
  // Only the newest answer is used
  const latest = useRef(0);

  const call = useCallback(async (what: string, path: string, options?: RequestInit): Promise<boolean> => {
    const id = ++latest.current;
    try {
      const found: Shop = await apiFetch(path, options);
      if (id === latest.current) {
        setShop(found);
        setProblem(null);
      }
      return true;
    } catch (e) {
      console.error(e);
      setProblem(shopError(what, e instanceof ApiError ? e.status : null, e instanceof ApiError ? e.detail : null));
      return false;
    }
  }, []);

  const load = useCallback(() => {
    const id = ++latest.current;
    return apiFetch('/api/ventures/shop').then(
      (found: Shop) => {
        if (id !== latest.current) return;
        setShop(found);
        setUnread(null);
      },
      (e: unknown) => {
        console.error(e);
        if (id === latest.current) setUnread(shopError('load the shop', e instanceof ApiError ? e.status : 0, e instanceof ApiError ? e.detail : null));
      },
    );
  }, []);

  // Again with each new list of drafts: one may have been asked for in Telegram or another tab
  useEffect(() => { void load(); }, [load, drafts]);

  const writing = shop?.jobs.filter(job => job.problem === null).length ?? 0;
  const before = useRef(0);
  useEffect(() => {
    if (writing < before.current) onDraft(); // one is there, or came to nothing
    before.current = writing;
    if (!writing) return;
    const timer = setInterval(() => void load(), WRITING_MS);
    return () => clearInterval(timer);
  }, [writing, load, onDraft]);

  const act = async (what: string, path: string, options: RequestInit): Promise<boolean> => {
    setBusy(true);
    const worked = await call(what, path, options);
    setBusy(false);
    void load(); // a look that began before this one ended may have put its answer aside
    return worked;
  };

  const saveFacts = async () => {
    if (!facts) return;
    const wrong = factsError(facts);
    setProblem(wrong);
    if (!wrong && await act('save them', '/api/ventures/shop/facts', { method: 'PUT', body: JSON.stringify(factsBody(facts)) })) setFacts(null);
  };

  const send = async () => {
    const wrong = askError(ask);
    setProblem(wrong);
    if (!wrong && await act('ask', '/api/ventures/shop/drafts', { method: 'POST', body: JSON.stringify(askBody(ask)) })) {
      setAsk({ ...NO_ASK, kind: ask.kind });
    }
  };

  const putBack = (job: ShopJob) => {
    if (typed(ask) && !window.confirm('Put this one in the form? What you have typed there now would be gone.')) return;
    setAsk(job.ask);
    void act('take it off', `/api/ventures/shop/jobs/${job.id}`, { method: 'DELETE' });
  };

  const earlier = followable(drafts);
  return (
    <section id="shop" aria-label="The machine shop" style={{
      background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '14px 16px', marginBottom: '28px',
    }}>
      <h2 style={{ fontSize: '15px', fontWeight: '700', margin: '0 0 4px' }}>The machine shop</h2>
      <p style={{ ...muted, margin: '0 0 12px' }}>
        Ask for a message to one person or business. The model on your PC writes it from the facts below and your own
        words. Prices, dates and what the shop can do should come from nowhere else: what is missing is left for you to
        fill in, and what looks unfounded is marked. The checks go by words and can miss something, so read every draft
        whole before you approve it, also one with no marks.
      </p>
      {problem && <div role="alert" style={{ ...red, marginBottom: '10px' }}>{problem}</div>}
      {unread && (
        <div role="alert" style={{ ...red, marginBottom: '10px' }}>
          {unread} <button onClick={() => void load()} style={button}>Try again</button>
        </div>
      )}
      {shop?.problem && <div role="alert" style={{ ...red, marginBottom: '10px' }}>{shop.problem}</div>}

      {shop?.facts && (facts ? (
        <form onSubmit={e => { e.preventDefault(); void saveFacts(); }} style={{ display: 'grid', gap: '10px', marginBottom: '16px' }}>
          {FACT_FIELDS.map(({ name, label: title, hint, rows }) => (
            <label key={name} style={label}>
              {title}
              <textarea value={facts[name]} onChange={e => setFacts({ ...facts, [name]: e.target.value })}
                placeholder={hint} rows={rows} readOnly={busy} style={field} />
            </label>
          ))}
          <div style={{ display: 'flex', gap: '8px' }}>
            <button type="submit" disabled={busy} style={good}>Save the facts</button>
            <button type="button" disabled={busy} onClick={() => { setFacts(null); setProblem(null); }} style={button}>Cancel</button>
          </div>
        </form>
      ) : (
        <div style={{ display: 'flex', gap: '10px', alignItems: 'center', flexWrap: 'wrap', marginBottom: '16px', fontSize: '12px' }}>
          <span style={{ color: shop.missing.length ? '#F59E0B' : 'var(--text-secondary)' }}>
            {shop.missing.length ? `Not written down yet: ${shop.missing.join(', ')}.` : 'The shop’s facts are written down.'}
          </span>
          <button onClick={() => setFacts(shop.facts ?? NO_FACTS)} style={button}>{shop.missing.length ? 'Write them down' : 'See or change them'}</button>
        </div>
      ))}

      {shop?.facts && !facts && (
        <form onSubmit={e => { e.preventDefault(); void send(); }} style={{ display: 'grid', gap: '10px' }}>
          <div role="group" aria-label="What to draft" style={{ display: 'flex', gap: '8px', flexWrap: 'wrap' }}>
            {ASK_KINDS.map(({ kind, label: title }) => (
              <button key={kind} type="button" aria-pressed={ask.kind === kind} onClick={() => setAsk({ ...ask, kind })}
                style={{ ...button, ...(ask.kind === kind ? { borderColor: 'var(--accent)', color: 'var(--text-primary)' } : {}) }}>{title}</button>
            ))}
          </div>
          {ask.kind === 'followup' && (
            <label style={label}>
              The draft it follows up on
              <select value={ask.follows} onChange={e => setAsk({ ...ask, follows: e.target.value })} disabled={busy} style={field}>
                <option value="">None: I paste the last message below</option>
                {ask.follows && !earlier.some(d => d.key === ask.follows) && <option value={ask.follows}>{ask.follows}</option>}
                {earlier.map(d => <option key={d.key} value={d.key}>{d.key} {d.label}</option>)}
              </select>
            </label>
          )}
          <label style={label}>
            {ask.kind === 'intro' ? 'The business' : 'Who it is for (if it isn’t in their message)'}
            <input value={ask.who} onChange={e => setAsk({ ...ask, who: e.target.value })} readOnly={busy} style={field} />
          </label>
          <label style={label}>
            {ask.kind === 'reply' ? 'Their message' : ask.kind === 'followup' ? 'The last message, or what they wrote since' : 'Anything they say about themselves (if it helps)'}
            <textarea value={ask.theirs} onChange={e => setAsk({ ...ask, theirs: e.target.value })} rows={ask.kind === 'reply' ? 6 : 3} readOnly={busy} style={field} />
          </label>
          <label style={label}>
            What you want to say
            <textarea value={ask.say} onChange={e => setAsk({ ...ask, say: e.target.value })} rows={2} readOnly={busy} style={field}
              placeholder="Such as: yes to the job, ask for the drawing. A price or date only if you give one here" />
          </label>
          <div style={{ display: 'flex', gap: '10px', alignItems: 'center', flexWrap: 'wrap' }}>
            <button type="submit" disabled={busy} style={good}>Draft it</button>
            <span style={muted}>It waits for your OK below when it’s written. Nothing is sent.</span>
          </div>
        </form>
      )}

      {shop && shop.jobs.length > 0 && (
        <ul style={{ listStyle: 'none', margin: '12px 0 0', padding: 0, display: 'grid', gap: '6px', fontSize: '12px' }}>
          {shop.jobs.map(job => (
            <li key={job.id} style={{ display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap', color: 'var(--text-secondary)' }}>
              {job.problem === null ? <span>{job.kind_name}: being written, asked for {ago(job.since)}.</span> : (
                <>
                  <span style={red}>{job.kind_name}: not written, {job.problem}.</span>
                  <button disabled={busy} onClick={() => putBack(job)}
                    style={button}>Put it back in the form</button>
                </>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
