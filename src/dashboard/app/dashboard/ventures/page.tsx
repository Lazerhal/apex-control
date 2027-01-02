'use client';
import { type CSSProperties, useCallback, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { ApiError, apiFetch } from '@/lib/api';
import { ago } from '@/lib/approvals';
import { ShopDesk } from '@/components/shop-desk';
import { openPlaces } from '@/lib/venture-shop';
import {
  type Copied,
  type Edit,
  type VentureDraft,
  type VentureRole,
  type Ventures,
  type VentureStep,
  SECTIONS,
  STATE_COLORS,
  STATE_LABELS,
  canMarkPosted,
  copyValue,
  draftName,
  draftsIn,
  editBody,
  editError,
  editOf,
  postedLabel,
  stepCall,
  stepError,
  waitingLine,
} from '@/lib/ventures';

// Drafts come and expire on their own
const REFRESH_MS = 60_000;

const muted: CSSProperties = { fontSize: '12px', color: 'var(--text-muted)' };
const button: CSSProperties = {
  padding: '6px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'transparent', color: 'var(--text-secondary)', fontSize: '12px', cursor: 'pointer',
};
const good: CSSProperties = { ...button, borderColor: '#10B98180', color: '#10B981' };
const danger: CSSProperties = { ...button, borderColor: '#EF444480', color: '#EF4444' };
const field: CSSProperties = {
  width: '100%', boxSizing: 'border-box', padding: '8px 10px', borderRadius: '7px',
  border: '1px solid var(--border-bright)', background: 'var(--bg-base)', color: 'var(--text-primary)',
  fontSize: '13px', fontFamily: 'inherit', resize: 'vertical',
};
const words: CSSProperties = {
  fontSize: '13px', color: 'var(--text-primary)', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere',
  padding: '10px 12px', borderRadius: '7px', background: 'var(--bg-base)', margin: '10px 0',
};
const alert: CSSProperties = {
  marginBottom: '16px', padding: '10px 14px', borderRadius: '8px', border: '1px solid #EF444460',
  background: '#EF444415', color: '#EF4444', fontSize: '13px', overflowWrap: 'anywhere',
};

function RoleCard({ role, drafts, active, onPick }: {
  role: VentureRole; drafts: VentureDraft[]; active: boolean; onPick: () => void;
}) {
  return (
    <section aria-label={`${role.name}, ${role.title}`} style={{
      background: 'var(--bg-surface)', border: `1px solid ${active ? 'var(--accent)' : 'var(--border)'}`,
      borderRadius: '10px', padding: '14px 16px', display: 'flex', flexDirection: 'column', gap: '8px',
    }}>
      <div style={{ display: 'flex', alignItems: 'baseline', gap: '8px', flexWrap: 'wrap' }}>
        <h2 style={{ fontSize: '15px', fontWeight: '700', margin: 0 }}>{role.name}</h2>
        <span style={{ fontSize: '12px', color: 'var(--text-secondary)' }}>{role.title}</span>
        <span style={{ ...muted, marginLeft: 'auto' }}>{role.who}</span>
      </div>
      <p style={{ ...muted, margin: 0 }}>{role.about}</p>
      {role.unread && <div role="alert" style={{ fontSize: '12px', color: '#F59E0B' }}>Could not read this just now.</div>}
      {role.lines.length > 0 && (
        <ul style={{ margin: 0, paddingLeft: '16px', fontSize: '12px', color: 'var(--text-secondary)', display: 'grid', gap: '4px' }}>
          {role.lines.map((line, n) => (
            <li key={n} style={{ overflowWrap: 'anywhere', color: line.tone === 'attention' ? '#F59E0B' : undefined }}>
              {line.page ? <Link href={line.page} style={{ color: 'inherit' }}>{line.text}</Link> : line.text}
            </li>
          ))}
        </ul>
      )}
      {role.requests.length > 0 && (
        <div style={{ fontSize: '12px', display: 'grid', gap: '4px' }}>
          {role.requests.slice(0, 3).map(req => (
            <Link key={req.key} href="/dashboard/approvals" style={{ color: 'var(--text-secondary)', overflowWrap: 'anywhere' }}>
              <span style={{ fontFamily: 'var(--mono)' }}>{req.key}</span> {req.title}
            </Link>
          ))}
          {role.requests.length > 3 && <Link href="/dashboard/approvals" style={muted}>{role.requests.length - 3} more on the Approvals page</Link>}
        </div>
      )}
      <div style={{ marginTop: 'auto', paddingTop: '4px', display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' }}>
        <span style={muted}>{waitingLine(role, drafts)}</span>
        {role.kinds.length > 0 && (
          <button onClick={onPick} aria-pressed={active} style={{ ...button, marginLeft: 'auto' }}>
            {active ? 'Show all drafts' : 'Only its drafts'}
          </button>
        )}
      </div>
    </section>
  );
}

function DraftCard({ draft, busy, onStep }: {
  draft: VentureDraft; busy: boolean;
  // Does the step and says whether it worked
  onStep: (draft: VentureDraft, step: VentureStep, body?: object) => Promise<boolean>;
}) {
  const [edit, setEdit] = useState<Edit | null>(null);
  const [wrong, setWrong] = useState<string | null>(null);
  const [reason, setReason] = useState<string | null>(null);
  const [copied, setCopied] = useState<Copied | 'failed' | null>(null);
  const [asFiled, setAsFiled] = useState(false);

  const save = async () => {
    if (!edit) return;
    const problem = editError(edit);
    setWrong(problem);
    if (!problem && await onStep(draft, 'change', editBody(edit))) setEdit(null);
  };

  const copy = async (what: Copied) => {
    try {
      await navigator.clipboard.writeText(copyValue(draft, what));
      setCopied(what);
    } catch (e) {
      console.error(e);
      setCopied('failed'); // the browser may not allow it, e.g. without https
    }
  };

  const color = STATE_COLORS[draft.state];
  const over = draft.state !== 'waiting' && draft.state !== 'ready';
  return (
    <article style={{
      background: 'var(--bg-surface)', border: '1px solid var(--border)', borderLeft: `3px solid ${color}`,
      borderRadius: '10px', padding: '14px 16px', opacity: over ? 0.75 : 1,
    }}>
      <div style={{ display: 'flex', gap: '10px', alignItems: 'baseline', flexWrap: 'wrap' }}>
        <span style={{ fontFamily: 'var(--mono)', fontSize: '12px', color: 'var(--text-muted)' }}>{draft.key}</span>
        <h3 style={{ fontSize: '14px', fontWeight: '600', margin: 0 }}>{draftName(draft)}</h3>
        <span style={{ fontSize: '12px', color }}>{STATE_LABELS[draft.state]}</span>
        <span style={{ ...muted, marginLeft: 'auto' }}>
          drafted {ago(draft.created_at)}
          {draft.state === 'waiting' && draft.expires_at ? `, expires ${new Date(draft.expires_at).toLocaleDateString()}` : ''}
        </span>
      </div>
      <div style={{ ...muted, marginTop: '4px', overflowWrap: 'anywhere' }}>Where: {draft.where}</div>

      {edit ? (
        <form onSubmit={e => { e.preventDefault(); void save(); }} style={{ margin: '10px 0' }}>
          {edit.subject !== null && (
            <input value={edit.subject} onChange={e => setEdit({ ...edit, subject: e.target.value })}
              aria-label={`Subject of ${draft.key}`} readOnly={busy} style={{ ...field, marginBottom: '8px' }} />
          )}
          <textarea value={edit.text} onChange={e => setEdit({ ...edit, text: e.target.value })}
            aria-label={`Words of ${draft.key}`} readOnly={busy} rows={10} style={field} />
          {wrong && <div role="alert" style={{ fontSize: '12px', color: '#EF4444', marginTop: '4px' }}>{wrong}</div>}
          <div style={{ display: 'flex', gap: '8px', marginTop: '8px' }}>
            <button type="submit" disabled={busy} style={good}>Save</button>
            <button type="button" disabled={busy} onClick={() => { setEdit(null); setWrong(null); }} style={button}>Cancel</button>
          </div>
        </form>
      ) : (
        <div style={words}>
          {draft.subject && <div style={{ fontWeight: '600', marginBottom: '8px' }}>{draft.subject}</div>}
          {draft.text}
        </div>
      )}

      {(draft.state === 'waiting' || draft.state === 'ready') && openPlaces(draft) > 0 && (
        <div style={{ fontSize: '12px', color: '#F59E0B', marginBottom: '6px' }}>
          {openPlaces(draft) === 1 ? 'One place is' : `${openPlaces(draft)} places are`} yours to fill in or check before you send it: see the square brackets.
        </div>
      )}
      {draft.why && <div style={{ ...muted, overflowWrap: 'anywhere' }}>Why: {draft.why}</div>}
      {draft.sources.length > 0 && (
        <details style={{ ...muted, marginTop: '4px' }}>
          <summary style={{ cursor: 'pointer' }}>What it rests on ({draft.sources.length})</summary>
          <ul style={{ margin: '4px 0 0', paddingLeft: '16px' }}>
            {draft.sources.map((source, n) => (
              <li key={n} style={{ overflowWrap: 'anywhere' }}>{source.label}{source.text ? `: ${source.text}` : ''}{source.url ? ` (${source.url})` : ''}</li>
            ))}
          </ul>
        </details>
      )}
      {draft.filed_text !== null && (
        <div style={{ ...muted, marginTop: '4px' }}>
          You changed its words.{' '}
          <button onClick={() => setAsFiled(!asFiled)} aria-expanded={asFiled}
            style={{ background: 'none', border: 'none', padding: 0, cursor: 'pointer', color: 'var(--accent)', fontSize: '12px' }}>
            {asFiled ? 'Hide the first version' : 'Show the first version'}
          </button>
          {asFiled && <div style={{ ...words, color: 'var(--text-secondary)' }}>{draft.filed_subject ? `${draft.filed_subject}\n\n` : ''}{draft.filed_text}</div>}
        </div>
      )}
      {draft.handed && (
        <div style={{ fontSize: '12px', marginTop: '4px', overflowWrap: 'anywhere', color: draft.handed.problem ? '#F59E0B' : '#10B981' }}>
          {draft.handed.url && <><a href={draft.handed.url} target="_blank" rel="noopener noreferrer" style={{ color: 'inherit' }}>{draft.handed.words}</a>. </>}
          {draft.handed.problem ? `${draft.handed.problem}.` : draft.state === 'ready' ? 'Look it over there, then start or schedule it yourself.' : null}
        </div>
      )}
      {draft.response_note && <div style={{ ...muted, marginTop: '4px', overflowWrap: 'anywhere' }}>You said: {draft.response_note}</div>}

      {draft.state === 'waiting' && !edit && (
        <div style={{ marginTop: '10px' }}>
          {reason !== null ? (
            <form onSubmit={e => { e.preventDefault(); void onStep(draft, 'reject', reason.trim() ? { note: reason.trim() } : undefined); }}
              style={{ display: 'flex', gap: '8px', flexWrap: 'wrap' }}>
              <input value={reason} onChange={e => setReason(e.target.value)} maxLength={2000} readOnly={busy} autoFocus
                placeholder="What is wrong with it? The next draft goes by that" aria-label={`Why you turn down ${draft.key}`}
                style={{ ...field, flex: 1, minWidth: '220px', width: 'auto' }} />
              <button type="submit" disabled={busy} style={danger}>Turn it down</button>
              <button type="button" disabled={busy} onClick={() => setReason(null)} style={button}>Cancel</button>
            </form>
          ) : (
            <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap', alignItems: 'center' }}>
              <button disabled={busy} onClick={() => void onStep(draft, 'approve', { draft_version: draft.version })} style={good}>Approve</button>
              <button disabled={busy} onClick={() => setEdit(editOf(draft))} style={button}>Edit</button>
              <button disabled={busy} onClick={() => setReason('')} style={danger}>Turn down</button>
              <span style={muted}>{draft.after}</span>
            </div>
          )}
        </div>
      )}
      {draft.state === 'ready' && (
        <div style={{ marginTop: '10px', display: 'flex', gap: '8px', flexWrap: 'wrap', alignItems: 'center' }}>
          {draft.subject && <button onClick={() => void copy('subject')} style={button}>{copied === 'subject' ? 'Copied' : 'Copy the subject'}</button>}
          <button onClick={() => void copy('text')} style={good}>{copied === 'text' ? 'Copied' : draft.subject ? 'Copy the email' : 'Copy the words'}</button>
          {canMarkPosted(draft) && (
            <button disabled={busy} onClick={() => void onStep(draft, 'mark as posted', { outcome: 'ok' })} style={button}>{postedLabel(draft)}</button>
          )}
          {copied === 'failed' && <span role="alert" style={{ fontSize: '12px', color: '#EF4444' }}>The browser didn’t let this page copy. Select the words instead.</span>}
        </div>
      )}
    </article>
  );
}

export default function VenturesPage() {
  const [data, setData] = useState<Ventures | null>(null);
  const [failed, setFailed] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [role, setRole] = useState<string | null>(null);
  const [busy, setBusy] = useState<ReadonlySet<string>>(() => new Set());
  // Only the newest load's answer is used, so a slow older one never brings an old list back
  const latest = useRef(0);

  const load = useCallback((): Promise<void> => {
    const id = ++latest.current;
    return apiFetch('/api/ventures').then(
      (found: Ventures) => {
        if (id !== latest.current) return;
        setData(found);
        setFailed(false);
      },
      (e: unknown) => {
        console.error(e);
        if (id === latest.current) setFailed(true);
      },
    );
  }, []);

  useEffect(() => {
    void load();
    const timer = setInterval(() => {
      if (document.visibilityState === 'visible') void load();
    }, REFRESH_MS);
    return () => clearInterval(timer);
  }, [load]);

  const step = async (draft: VentureDraft, what: VentureStep, body?: object): Promise<boolean> => {
    setBusy(prev => new Set(prev).add(draft.id));
    setProblem(null);
    let worked = false;
    try {
      const { path, method } = stepCall(draft, what);
      await apiFetch(path, { method, body: body ? JSON.stringify(body) : undefined });
      worked = true;
    } catch (e) {
      console.error(e);
      setProblem(stepError(draft.key, what, e instanceof ApiError ? e.status : null, e instanceof ApiError ? e.detail : null));
    }
    await load(); // either way: a 409 means that it moved on
    setBusy(prev => {
      const next = new Set(prev);
      next.delete(draft.id);
      return next;
    });
    return worked;
  };

  if (!data) {
    return failed
      ? <div role="alert" style={alert}>Could not load Ventures. <button onClick={() => void load()} style={button}>Try again</button></div>
      : <div style={{ color: 'var(--text-muted)', fontFamily: 'var(--mono)', fontSize: '13px' }}>Loading...</div>;
  }
  const picked = data.roles.find(r => r.id === role) ?? null;
  return (
    <div>
      <div style={{ marginBottom: '20px', display: 'flex', alignItems: 'flex-start', gap: '12px' }}>
        <div style={{ flex: 1 }}>
          <h1 style={{ fontSize: '22px', fontWeight: '700', margin: '0 0 4px' }}>Ventures</h1>
          <p style={{ fontSize: '13px', color: 'var(--text-muted)', margin: 0 }}>
            The business roles, what each sees now, and the drafts they prepared for you. APEX sends and posts
            nothing from here: a draft you approve is marked as approved and ready for you to copy.
          </p>
        </div>
        <button onClick={() => void load()} style={button}>Refresh</button>
      </div>

      {problem && <div role="alert" style={alert}>{problem}</div>}
      {failed && <div role="alert" style={alert}>Could not refresh: this is from the last load.</div>}

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(240px, 100%), 1fr))', gap: '12px', marginBottom: '28px' }}>
        {data.roles.map(r => (
          <RoleCard key={r.id} role={r} drafts={data.drafts} active={r.id === role} onPick={() => setRole(r.id === role ? null : r.id)} />
        ))}
      </div>

      <ShopDesk drafts={data.drafts} onDraft={load} />

      {SECTIONS.map(section => {
        const drafts = draftsIn(data.drafts, section.states, picked?.id ?? null);
        if (!drafts.length && !section.empty) return null;
        return (
          <section key={section.title} style={{ marginBottom: '24px' }}>
            <h2 style={{ fontSize: '15px', fontWeight: '700', margin: '0 0 10px' }}>
              {section.title}{picked ? `, ${picked.name}` : ''} <span style={{ ...muted, fontWeight: '400' }}>{drafts.length || ''}</span>
            </h2>
            {drafts.length === 0 ? (
              <div style={{ padding: '20px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px' }}>{section.empty}</div>
            ) : (
              <div style={{ display: 'grid', gap: '10px' }}>
                {drafts.map(draft => <DraftCard key={draft.id} draft={draft} busy={busy.has(draft.id)} onStep={step} />)}
              </div>
            )}
          </section>
        );
      })}
    </div>
  );
}
