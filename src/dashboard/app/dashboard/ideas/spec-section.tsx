'use client';
import { type CSSProperties, useCallback, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { ApiError, apiFetch } from '@/lib/api';
import { ago } from '@/lib/ideas';
import {
  COMMENT_MAX,
  type IdeaSpec,
  type SpecVersion,
  type SpecVersionText,
  filedNote,
  missingNote,
  requestNote,
  specError,
  specFormError,
  specHeadline,
  versionLine,
} from '@/lib/idea-spec';

const muted: CSSProperties = { fontSize: '12px', color: 'var(--text-muted)' };

const link: CSSProperties = {
  background: 'none', border: 'none', padding: 0, cursor: 'pointer', color: 'var(--accent)', fontSize: '12px',
};

const field: CSSProperties = {
  width: '100%', boxSizing: 'border-box', padding: '8px 10px', borderRadius: '7px',
  border: '1px solid var(--border-bright)', background: 'var(--bg-base)', color: 'var(--text-primary)',
  fontSize: '12px', fontFamily: 'inherit', resize: 'vertical',
};

const body: CSSProperties = {
  fontSize: '12px', color: 'var(--text-secondary)', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere',
  marginTop: '8px', padding: '10px 12px', borderRadius: '7px', background: 'var(--bg-base)',
};

// How often a spec that is being drafted is looked at again
const WAITING_MS = 30_000;

type Draft = { text: string; base: number };

// Edits that aren't saved yet, by idea: they outlive closing the idea, or opening another
const unsaved = new Map<string, Draft>();
// What makes the section that is on the page load again, by idea. A step that ends after its own
// section was closed tells the one opened since
const shown = new Map<string, () => void>();

// One idea's build spec: read it, change it, approve it, or have it drafted (again). onStatus: called
// with the idea's status after each load, so the list above shows the same. status: the idea's own, so
// that a step in Telegram shows here too. refresh: a number that changes when the page's Refresh is pressed
export default function SpecSection({ ideaId, status, refresh, onStatus }: {
  ideaId: string; status: string; refresh: number; onStatus: (id: string, status: string) => void;
}) {
  const [spec, setSpec] = useState<IdeaSpec | null>(null);
  const [failed, setFailed] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [open, setOpen] = useState(() => unsaved.has(ideaId));
  // The text being edited and the version it was started from
  const [draft, keepDraft] = useState<Draft | null>(() => unsaved.get(ideaId) ?? null);
  const setDraft = (next: Draft | null) => {
    if (next) unsaved.set(ideaId, next);
    else unsaved.delete(ideaId);
    keepDraft(next);
  };
  const [comment, setComment] = useState<string | null>(null);
  const [old, setOld] = useState<SpecVersionText | null>(null);
  const [looks, setLooks] = useState(0);
  const look = useCallback(() => setLooks(n => n + 1), []);
  useEffect(() => {
    shown.set(ideaId, look);
    return () => { if (shown.get(ideaId) === look) shown.delete(ideaId); };
  }, [ideaId, look]);
  // A load that ends after a change must not bring the old spec back
  const changes = useRef(0);

  useEffect(() => {
    let newest = true;
    const before = changes.current;
    apiFetch(`/api/ideas/${ideaId}/spec`).then(
      (loaded: IdeaSpec) => {
        if (!newest || changes.current !== before) return;
        setSpec(loaded);
        setFailed(false);
        if (loaded.request) setNotice(null); // the request's own line says it from here on
        // The idea was closed and opened again while this text was being saved: it is in
        const kept = unsaved.get(ideaId);
        if (kept && loaded.now && loaded.now.number > kept.base && kept.text.trim() === loaded.now.text) {
          unsaved.delete(ideaId);
          keepDraft(null);
        }
        onStatus(ideaId, loaded.idea_status);
      },
      (e: unknown) => {
        console.error(e);
        if (newest && changes.current === before) setFailed(true);
      },
    );
    return () => { newest = false; };
  }, [ideaId, status, refresh, looks, onStatus]);

  const waiting = !!spec?.request;
  useEffect(() => {
    if (!waiting) return;
    const timer = setInterval(look, WAITING_MS);
    return () => clearInterval(timer);
  }, [waiting, look]);

  // Runs one step and says why it failed; true when it worked
  const run = async (step: () => Promise<void>): Promise<boolean> => {
    setBusy(true);
    setProblem(null);
    setNotice(null);
    try {
      await step();
      return true;
    } catch (e) {
      console.error(e);
      setProblem(specError(e instanceof ApiError ? e.status : null, e instanceof ApiError ? e.detail : null));
      // Something changed since the last load: show it as it is now
      if (e instanceof ApiError && e.status === 409) look();
      return false;
    } finally {
      setBusy(false);
      if (shown.get(ideaId) !== look) shown.get(ideaId)?.();
    }
  };

  const change = (path: string, method: string, data: object) => run(async () => {
    changes.current++;
    const saved: IdeaSpec = await apiFetch(`/api/ideas/${ideaId}/spec${path}`, { method, body: JSON.stringify(data) });
    changes.current++; // a load that began meanwhile may not know of the change
    setSpec(saved);
    setFailed(false);
    onStatus(ideaId, saved.idea_status);
  });

  const ask = (path: string, data: object) => run(async () => {
    setNotice(filedNote(await apiFetch(`/api/ideas/${ideaId}${path}`, { method: 'POST', body: JSON.stringify(data) })));
    look();
  });

  // The version his text comes after. Normally the one he started from; when a newer one came in
  // while he was writing, the page shows that one below his text, and he may still save on top of it
  const savesOver = Math.max(draft?.base ?? 0, spec?.now?.number ?? 0);
  const overtaken = draft !== null && savesOver > draft.base;

  const save = async () => {
    if (!draft) return;
    const wrong = specFormError(draft.text);
    if (wrong) {
      setProblem(wrong);
      return;
    }
    if (await change('', 'PUT', { text: draft.text.trim(), base: savesOver })) {
      // Closed and opened again meanwhile, he may have typed on: that isn't saved yet, so it stays.
      // The section opened since loads again now, and closes its editor itself if he didn't
      if (unsaved.get(ideaId) === draft && (shown.get(ideaId) ?? look) === look) unsaved.delete(ideaId);
      keepDraft(null);
    }
  };

  const redraft = async () => {
    if (await ask('/spec/redraft', { comment: comment?.trim() || null, base: spec?.now?.number })) setComment(null);
  };

  const show = (version: SpecVersion) => run(async () => {
    setOld(await apiFetch(`/api/ideas/${ideaId}/spec/versions/${version.number}`));
  });

  const bringBack = async () => {
    if (old && spec?.now && await change('', 'PUT', { text: old.text, base: spec.now.number })) setOld(null);
  };

  if (!spec) return <div style={{ ...muted, marginBottom: '6px' }}>{failed ? 'Could not load the spec.' : 'Loading the spec...'}</div>;
  const now = spec.now;
  const incomplete = missingNote(spec);
  const request = requestNote(spec);
  return (
    <div style={{ borderTop: '1px solid var(--border)', paddingTop: '10px', marginBottom: '6px' }}>
      <div style={{ display: 'flex', gap: '12px', alignItems: 'baseline', flexWrap: 'wrap' }}>
        <span style={{ fontSize: '12px', fontWeight: '600' }}>Build spec</span>
        <span style={{ fontSize: '12px', color: spec.state === 'approved' ? '#10B981' : 'var(--text-secondary)' }}>{specHeadline(spec)}</span>
        <span style={{ flex: 1 }} />
        {now && <button onClick={() => setOpen(!open)} aria-expanded={open} style={link}>{open ? 'Hide the spec' : 'Read the spec'}</button>}
        {!now && !spec.closed && !request && (
          <button onClick={() => ask('/build', {})} disabled={busy} style={link}>Draft a spec</button>
        )}
      </div>
      {request && (
        <div style={{ ...muted, marginTop: '4px', overflowWrap: 'anywhere' }}>
          {request} {!spec.request?.approved && <Link href="/dashboard/approvals" style={{ color: 'var(--accent)' }}>Open Approvals</Link>}
        </div>
      )}
      {notice && !request && <div role="status" style={{ ...muted, marginTop: '4px' }}>{notice}</div>}
      {failed && <div role="alert" style={{ fontSize: '12px', color: '#EF4444', marginTop: '4px' }}>Could not refresh the spec: this is from the last load.</div>}
      {problem && <div role="alert" style={{ fontSize: '12px', color: '#EF4444', marginTop: '4px', overflowWrap: 'anywhere' }}>{problem}</div>}

      {open && now && (
        <div>
          {draft ? (
            <form onSubmit={e => { e.preventDefault(); save(); }} style={{ marginTop: '8px' }}>
              <textarea
                value={draft.text}
                onChange={e => setDraft({ ...draft, text: e.target.value })}
                aria-label="Build spec"
                readOnly={busy}
                rows={24}
                style={{ ...field, fontFamily: 'var(--mono)' }}
              />
              <div style={{ display: 'flex', gap: '12px', marginTop: '6px', flexWrap: 'wrap' }}>
                <button type="submit" disabled={busy} style={link}>Save as version {savesOver + 1}</button>
                <button type="button" disabled={busy} onClick={() => { setDraft(null); setProblem(null); }} style={{ ...link, color: 'var(--text-muted)' }}>Cancel</button>
                <span style={muted}>Version {savesOver} is kept. Leave the headings as they are.</span>
              </div>
              {overtaken && (
                <>
                  <div role="status" style={{ fontSize: '12px', color: '#F59E0B', marginTop: '8px' }}>Version {now.number} came in while you were writing. This is it; saving puts your text after it.</div>
                  <div style={body}>{now.text}</div>
                </>
              )}
            </form>
          ) : (
            <>
              <div style={{ ...muted, marginTop: '6px', overflowWrap: 'anywhere' }}>{versionLine(now)}{now.at ? `, ${ago(now.at)}` : ''}</div>
              <div style={body}>{now.text}</div>
              {incomplete && <div style={{ fontSize: '12px', color: '#F59E0B', marginTop: '6px' }}>{incomplete}</div>}
              {!spec.closed && (
                <div style={{ display: 'flex', gap: '12px', marginTop: '8px', flexWrap: 'wrap' }}>
                  {spec.state === 'ready' && !incomplete && (
                    <button onClick={() => change('/approve', 'POST', { version: now.number })} disabled={busy} style={{ ...link, fontWeight: '600' }}>Approve this version</button>
                  )}
                  <button onClick={() => { setDraft({ text: now.text, base: now.number }); setComment(null); }} disabled={busy} style={link}>Edit</button>
                  {!spec.request?.approved && (
                    <button onClick={() => setComment(comment === null ? '' : null)} disabled={busy} aria-expanded={comment !== null} style={link}>Ask for another draft</button>
                  )}
                  {spec.state === 'approved' && <span style={muted}>A change takes your approval back.</span>}
                </div>
              )}
              {comment !== null && !spec.closed && (
                <form onSubmit={e => { e.preventDefault(); redraft(); }} style={{ marginTop: '8px' }}>
                  <textarea
                    value={comment}
                    onChange={e => setComment(e.target.value)}
                    maxLength={COMMENT_MAX}
                    placeholder="What should change? Leave it empty for a new draft from the idea as it is now."
                    aria-label="What should change in the spec"
                    readOnly={busy}
                    rows={3}
                    style={field}
                  />
                  <button type="submit" disabled={busy} style={link}>Ask the local model</button>
                </form>
              )}
            </>
          )}
          {spec.earlier.length > 0 && (
            <div style={{ marginTop: '10px' }}>
              <div style={muted}>Earlier versions</div>
              {spec.earlier.map(version => (
                <div key={version.number} style={{ marginTop: '4px' }}>
                  <button
                    onClick={() => (old?.number === version.number ? setOld(null) : show(version))}
                    aria-expanded={old?.number === version.number}
                    disabled={busy}
                    style={{ ...link, textAlign: 'left', overflowWrap: 'anywhere' }}
                  >{versionLine(version)}{version.at ? `, ${ago(version.at)}` : ''}</button>
                  {old?.number === version.number && (
                    <>
                      <div style={body}>{old.text}</div>
                      {!spec.closed && !draft && <button onClick={bringBack} disabled={busy} style={{ ...link, marginTop: '6px' }}>Bring this one back</button>}
                    </>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
