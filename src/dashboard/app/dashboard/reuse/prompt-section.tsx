'use client';
import { type CSSProperties, type ReactNode, useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, apiFetch } from '@/lib/api';
import { ago } from '@/lib/findings';
import {
  KINDS,
  MAX_LIMIT,
  PAGE,
  type PromptDetail,
  type PromptForm,
  type PromptItem,
  type PromptList,
  REDACTED_NOTE,
  bodyOf,
  buildText,
  costText,
  emptyForm,
  formOf,
  promptError,
  promptPath,
  promptsPath,
  routingText,
  sourceText,
  wasRedacted,
  withChange,
  withUse,
  withSaved,
} from '@/lib/prompts';

const button: CSSProperties = {
  padding: '6px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'transparent', color: 'var(--text-secondary)', fontSize: '12px', cursor: 'pointer',
  flexShrink: 0,
};
const primary: CSSProperties = { ...button, background: 'var(--accent)', borderColor: 'var(--accent)', color: '#fff' };
const field: CSSProperties = {
  padding: '8px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'var(--bg-surface)', color: 'var(--text-primary)', fontSize: '13px', fontFamily: 'inherit',
};
const card: CSSProperties = { background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '12px 16px' };
const muted: CSSProperties = { fontSize: '12px', color: 'var(--text-muted)' };
const long: CSSProperties = {
  margin: 0, padding: '10px 12px', borderRadius: '8px', border: '1px solid var(--border)', fontSize: '13px',
  color: 'var(--text-secondary)', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', maxHeight: '360px', overflowY: 'auto',
};

// How long after the last key a search is sent
const SEARCH_WAIT_MS = 300;

function failure(what: string, e: unknown): string {
  console.error(e);
  return e instanceof ApiError ? promptError(what, e.status, e.detail) : promptError(what, null, null);
}

function Labelled({ label, wide, children }: { label: string; wide?: boolean; children: ReactNode }) {
  return (
    <label style={{ display: 'flex', flexDirection: 'column', gap: '4px', gridColumn: wide ? '1 / -1' : undefined }}>
      <span style={{ fontSize: '11px', color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.05em' }}>{label}</span>
      {children}
    </label>
  );
}

// The form, above the list: inside it, a new search would take away what is being typed
function Editor({ initial, isNew, busy, error, onSave, onCancel }: {
  initial: PromptForm;
  isNew: boolean;
  busy: boolean;
  error: string | null;
  onSave: (form: PromptForm) => void;
  onCancel: () => void;
}) {
  const [form, setForm] = useState(initial);
  const box = useRef<HTMLFormElement>(null);
  useEffect(() => { box.current?.scrollIntoView({ block: 'nearest' }); }, []);
  const set = (key: keyof PromptForm) => (e: { target: { value: string } }) =>
    setForm(prev => ({ ...prev, [key]: e.target.value }));
  return (
    <form ref={box} aria-label={isNew ? 'Add a prompt' : `Edit ${initial.title}`} onSubmit={e => { e.preventDefault(); onSave(form); }} style={{ ...card, marginBottom: '14px', borderColor: 'var(--accent)' }}>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: '12px' }}>
        <Labelled label="Prompt" wide>
          <textarea value={form.prompt} onChange={set('prompt')} rows={5} maxLength={50_000} style={{ ...field, resize: 'vertical' }} />
        </Labelled>
        <Labelled label="What it gave" wide>
          <textarea value={form.result} onChange={set('result')} rows={4} maxLength={50_000} style={{ ...field, resize: 'vertical' }} />
        </Labelled>
        <Labelled label={isNew ? 'Title (or its first line)' : 'Title'}><input value={form.title} onChange={set('title')} maxLength={120} style={field} /></Labelled>
        <Labelled label="Kind">
          <select value={form.kind} onChange={set('kind')} style={field}>
            {KINDS.map(k => <option key={k} value={k}>{k}</option>)}
          </select>
        </Labelled>
        <Labelled label="Model"><input value={form.model} onChange={set('model')} maxLength={100} placeholder="Claude Opus" style={field} /></Labelled>
        <Labelled label="Project key"><input value={form.project} onChange={set('project')} maxLength={5} placeholder="APX" style={field} /></Labelled>
        <Labelled label="Link"><input value={form.link} onChange={set('link')} maxLength={500} placeholder="https://" style={field} /></Labelled>
        <Labelled label="Tags (comma separated)"><input value={form.tags} onChange={set('tags')} style={field} /></Labelled>
        <Labelled label="Rating">
          <select value={form.rating} onChange={set('rating')} style={field}>
            <option value="">not rated</option>
            {[5, 4, 3, 2, 1].map(n => <option key={n} value={String(n)}>{'★'.repeat(n)}</option>)}
          </select>
        </Labelled>
        <Labelled label="Note" wide><input value={form.note} onChange={set('note')} maxLength={2000} placeholder="Why it worked" style={field} /></Labelled>
      </div>
      {error && <div role="alert" style={{ marginTop: '10px', color: '#EF4444', fontSize: '13px' }}>{error}</div>}
      <div style={{ display: 'flex', gap: '8px', justifyContent: 'flex-end', marginTop: '12px' }}>
        <button type="button" style={button} onClick={onCancel} disabled={busy}>Cancel</button>
        <button type="submit" style={{ ...primary, cursor: busy ? 'wait' : 'pointer' }} disabled={busy}>{busy ? 'Saving...' : 'Save'}</button>
      </div>
    </form>
  );
}

// Scribe's prompt archive (src/scribe/prompt_archive.py): prompts that worked, what they gave and
// which model did it
export default function PromptSection() {
  const [typed, setTyped] = useState('');
  const [search, setSearch] = useState('');
  const [kind, setKind] = useState('all');
  const [best, setBest] = useState(false);
  const [limit, setLimit] = useState(PAGE);
  // The last list, and what was asked for: one for other filters is dimmed until theirs comes
  const [loaded, setLoaded] = useState<{ filters: string; list: PromptList | null; failed: boolean } | null>(null);
  // The whole entry that is open; a closed one is read again when it opens
  const [open, setOpen] = useState<{ id: string; entry: PromptDetail | null } | null>(null);
  // The last one saved, shown until the filters change even where the list doesn't have it
  const [saved, setSaved] = useState<{ filters: string; entry: PromptDetail } | null>(null);
  // Counts what was asked about the open entry, so a slow older answer never overwrites a newer one
  const asked = useRef(0);
  // null: no form; 'new': adding; otherwise the entry being edited, as it was
  const [editing, setEditing] = useState<'new' | PromptDetail | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [said, setSaid] = useState<{ ok: boolean; text: string } | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    const timer = setTimeout(() => { setSearch(typed); setLimit(PAGE); }, SEARCH_WAIT_MS);
    return () => clearTimeout(timer);
  }, [typed]);

  // How many are asked for is no filter: a list stays when Show more fails
  const filters = promptsPath({ search, kind, best });
  const path = promptsPath({ search, kind, best, limit });
  // Only the newest load's answer is used, so a slow older one never overwrites it
  const latest = useRef(0);
  const load = useCallback((): Promise<void> => {
    const id = ++latest.current;
    return apiFetch(path).then(
      (list: PromptList) => { if (id === latest.current) setLoaded({ filters, list, failed: false }); },
      (e: unknown) => {
        console.error(e);
        if (id === latest.current) setLoaded(prev => ({ filters, list: prev?.filters === filters ? prev.list : null, failed: true }));
      },
    );
  }, [filters, path]);
  useEffect(() => { load(); }, [load]);
  // As they are when a save is done, not when it began
  const now = useRef({ load, filters });
  useEffect(() => { now.current = { load, filters }; }, [load, filters]);

  // At once, so the list is right even when it can't be loaded again
  const changed = (id: string, entry: PromptDetail | null) =>
    setLoaded(prev => prev?.list ? { ...prev, list: withChange(prev.list, id, entry) } : prev);

  const show = async (item: PromptItem) => {
    const id = ++asked.current;
    if (open?.id === item.id) { setOpen(null); return; }
    setSaid(null);
    setOpen({ id: item.id, entry: null });
    try {
      const entry: PromptDetail = await apiFetch(promptPath(item.id));
      if (id === asked.current) setOpen({ id: item.id, entry });
    } catch (e) {
      if (id !== asked.current) return;
      setOpen(null);
      setSaid({ ok: false, text: failure('open it', e) });
    }
  };

  const save = async (form: PromptForm) => {
    const before = editing === 'new' || editing === null ? undefined : editing;
    const result = bodyOf(form, before && formOf(before));
    if ('error' in result) { setFormError(result.error); return; }
    if (before && !Object.keys(result.body).length) { setEditing(null); return; }
    setBusy(true);
    setFormError(null);
    try {
      const entry: PromptDetail = await apiFetch(before ? promptPath(before.id) : '/api/prompts', {
        method: before ? 'PATCH' : 'POST', body: JSON.stringify(result.body),
      });
      ++asked.current;
      setEditing(null);
      setOpen({ id: entry.id, entry });
      setSaved({ filters: now.current.filters, entry });
      changed(entry.id, entry);
      setSaid({ ok: true, text: wasRedacted(result.body, entry) ?`Saved. ${REDACTED_NOTE}` : 'Saved.' });
      await now.current.load();
    } catch (e) {
      setFormError(failure('save it', e));
    }
    setBusy(false);
  };

  const copy = async (entry: PromptDetail) => {
    const id = ++asked.current;
    setSaid(null);
    try {
      await navigator.clipboard.writeText(entry.prompt);
    } catch (e) {
      console.error(e);
      setSaid({ ok: false, text: 'The browser did not allow copying. Select the prompt and copy it by hand.' });
      return;
    }
    setSaid({ ok: true, text: 'Prompt copied.' });
    try {
      const used: PromptDetail = await apiFetch(promptPath(entry.id, 'used'), { method: 'POST' });
      setLoaded(prev => prev?.list
        ? { ...prev, list: { ...prev.list, items: prev.list.items.map(item => withUse(item, used)) } } : prev);
      setSaved(prev => prev && { ...prev, entry: withUse(prev.entry, used) });
      if (id === asked.current) setOpen({ id: entry.id, entry: used });
    } catch (e) {
      console.error(e); // it was copied all the same
    }
  };

  const remove = async (entry: PromptDetail) => {
    if (!window.confirm(`Delete "${entry.title}" from the archive?`)) return;
    setBusy(true);
    setSaid(null);
    try {
      await apiFetch(promptPath(entry.id), { method: 'DELETE' });
      ++asked.current;
      setOpen(null);
      setSaved(prev => (prev?.entry.id === entry.id ? null : prev));
      changed(entry.id, null);
    } catch (e) {
      setSaid({ ok: false, text: failure('delete it', e) });
    }
    await now.current.load();
    setBusy(false);
  };

  const older = loaded !== null && loaded.filters !== filters;
  // An empty list says nothing about other filters: wait for theirs
  const list = older && !loaded.list?.items.length ? null : loaded?.list ?? null;
  const kept = saved?.filters === filters ? saved.entry : null;
  const items = list || kept ? withSaved(list?.items ?? [], kept) : null;
  const failed = !older && loaded?.failed;
  const filtered = search.trim() !== '' || kind !== 'all';

  return (
    <section aria-labelledby="prompts-title" style={{ marginTop: '36px' }}>
      <div style={{ display: 'flex', alignItems: 'flex-start', gap: '12px', marginBottom: '14px', flexWrap: 'wrap' }}>
        <div style={{ flex: 1, minWidth: '240px' }}>
          <h2 id="prompts-title" style={{ fontSize: '17px', fontWeight: '700', margin: '0 0 4px' }}>Prompts that worked</h2>
          <p style={{ fontSize: '13px', color: 'var(--text-muted)', margin: 0 }}>
            Every Forge request you merged, the Scout answers you kept, and what you add here, with
            what each gave and which model did it
          </p>
        </div>
        <button style={button} onClick={() => load()}>Refresh</button>
        <button style={primary} disabled={editing !== null} onClick={() => { setEditing('new'); setFormError(null); setSaid(null); }}>Add prompt</button>
      </div>

      {list && list.routing.length > 0 && (
        <details style={{ ...card, marginBottom: '14px' }}>
          <summary style={{ fontSize: '13px', cursor: 'pointer' }}>What worked, by model</summary>
          <ul style={{ margin: '10px 0 0', paddingLeft: '18px', fontSize: '12px', color: 'var(--text-secondary)' }}>
            {list.routing.map(r => (
              <li key={`${r.kind} ${r.model}`} style={{ marginBottom: '4px', overflowWrap: 'anywhere' }}>
                {r.kind}, <span style={{ fontFamily: 'var(--mono)' }}>{r.model}</span>: {routingText(r)}
              </li>
            ))}
          </ul>
        </details>
      )}

      {editing !== null && (
        <Editor
          key={editing === 'new' ? 'new' : editing.id}
          initial={editing === 'new' ? emptyForm() : formOf(editing)}
          isNew={editing === 'new'} busy={busy} error={formError} onSave={save} onCancel={() => setEditing(null)}
        />
      )}

      <div style={{ display: 'flex', gap: '8px', marginBottom: '14px', flexWrap: 'wrap', alignItems: 'center' }}>
        <input value={typed} onChange={e => setTyped(e.target.value)} placeholder="Search prompts and results" aria-label="Search prompts and results" maxLength={200} style={{ ...field, flex: 1, minWidth: '200px' }} />
        <select value={kind} onChange={e => { setKind(e.target.value); setLimit(PAGE); }} aria-label="Kind" style={field}>
          <option value="all">any kind</option>
          {KINDS.map(k => <option key={k} value={k}>{k}</option>)}
        </select>
        <select value={best ? 'best' : 'newest'} onChange={e => { setBest(e.target.value === 'best'); setLimit(PAGE); }} aria-label="Order" style={field}>
          <option value="newest">newest first</option>
          <option value="best">best first</option>
        </select>
      </div>

      {said && <div role={said.ok ? 'status' : 'alert'} style={{ marginBottom: '12px', fontSize: '13px', color: said.ok ? 'var(--text-secondary)' : '#EF4444' }}>{said.text}</div>}
      {failed && (
        <div role="alert" style={{ marginBottom: '12px', padding: '10px 14px', borderRadius: '8px', border: '1px solid #EF444460', background: '#EF444415', color: '#EF4444', fontSize: '13px' }}>
          {list ? 'Could not load the prompts again, so this list may be out of date.' : 'Could not load the prompts.'}
        </div>
      )}

      {!items ? (!failed &&<div style={muted}>Loading...</div>) : items.length === 0 ? (
        <div style={{ padding: '24px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px' }}>
          {filtered ? 'No archived prompt matches.' : 'Nothing is archived yet. Merged Forge requests come in within the hour.'}
        </div>
      ) : (
        <div aria-busy={older} style={{ display: 'flex', flexDirection: 'column', gap: '8px', opacity: older ? 0.5 : 1 }}>
          {items.map(listed => {
            const expanded = open?.id === listed.id;
            const entry = expanded ? open.entry : null;
            const item = entry ?? listed; // its head says the same as the open part under it
            const cost = costText(item.cost_usd, item.on_a_plan);
            const build = buildText(item);
            return (
              <div key={item.id} style={card}>
                <button onClick={() => show(item)} aria-expanded={expanded} style={{ background: 'none', border: 'none', padding: 0, margin: '0 0 4px', color: 'var(--text-primary)', fontSize: '14px', fontWeight: '500', cursor: 'pointer', textAlign: 'left', overflowWrap: 'anywhere' }}>{item.title}</button>
                <div style={{ ...muted, display: 'flex', gap: '10px', flexWrap: 'wrap' }}>
                  {item.project && <span style={{ color: 'var(--accent)', fontFamily: 'var(--mono)' }}>{item.project.key || item.project.apex_id}</span>}
                  <span>{sourceText(item)}</span>
                  <span>{item.kind}</span>
                  {item.model && <span style={{ fontFamily: 'var(--mono)' }}>{item.model}</span>}
                  {item.rating !== null && <span aria-label={`rated ${item.rating} of 5`} style={{ color: '#10B981' }}>{'★'.repeat(item.rating)}</span>}
                  {item.used_count > 0 && <span>copied {item.used_count}×</span>}
                  <span>{ago(item.worked_at)}</span>
                  {item.tags.map(t => <span key={t}>#{t}</span>)}
                </div>
                {expanded && !entry && <div style={{ ...muted, marginTop: '10px' }}>Loading...</div>}
                {entry && (
                  <div style={{ marginTop: '12px', paddingTop: '12px', borderTop: '1px solid var(--border)', display: 'flex', flexDirection: 'column', gap: '8px' }}>
                    <div style={muted}>Prompt</div>
                    <pre style={{ ...long, fontFamily: 'inherit' }}>{entry.prompt}</pre>
                    <div style={muted}>What it gave</div>
                    {entry.result
                      ? <pre style={{ ...long, fontFamily: 'inherit' }}>{entry.result}</pre>
                      : <div style={muted}>{entry.result_pending ? 'Its PR has not been read yet.' : 'Nothing was noted.'}</div>}
                    {entry.note && <div style={{ fontSize: '13px', color: 'var(--text-secondary)', overflowWrap: 'anywhere' }}>{entry.note}</div>}
                    <div style={{ ...muted, display: 'flex', gap: '10px', flexWrap: 'wrap' }}>
                      {build && <span>{build}</span>}
                      {cost && <span>{cost}</span>}
                      {entry.fallback_reason && <span>an earlier model gave no answer: {entry.fallback_reason}</span>}
                      {entry.link && <a href={entry.link} target="_blank" rel="noopener noreferrer" style={{ color: 'var(--accent)' }}>{entry.source === 'forge' ? 'Open the PR' : 'Open the link'}</a>}
                    </div>
                    {entry.redacted && <div style={muted}>{REDACTED_NOTE}</div>}
                    <div style={{ display: 'flex', gap: '6px', flexWrap: 'wrap' }}>
                      <button style={primary} onClick={() => copy(entry)}>Copy prompt</button>
                      <button style={button} disabled={busy || editing !== null} onClick={() => { setEditing(entry); setFormError(null); setSaid(null); }}>Edit</button>
                      <button style={{ ...button, cursor: busy ? 'wait' : 'pointer' }} disabled={busy || editing !== null} onClick={() => remove(entry)}>Delete</button>
                    </div>
                  </div>
                )}
              </div>
            );
          })}
          {list && list.total > list.items.length && (limit < MAX_LIMIT
            ? <button style={{ ...button, alignSelf: 'flex-start' }} onClick={() => setLimit(l => Math.min(l + PAGE, MAX_LIMIT))}>Show more ({list.total - list.items.length} left)</button>
            : <p style={{ ...muted, margin: 0 }}>{list.total - list.items.length} more: search to find them.</p>)}
        </div>
      )}
    </section>
  );
}
