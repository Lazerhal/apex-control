'use client';
import { type CSSProperties, type ReactNode, useCallback, useEffect, useRef, useState } from 'react';
import SuggestionsSection from './suggestions-section';
import { ApiError, apiFetch } from '@/lib/api';
import { ago } from '@/lib/findings';
import {
  type AssetForm,
  QUALITY_LABELS,
  type ReuseAsset,
  type ReuseData,
  TYPES,
  assetPath,
  bodyOf,
  checkLines,
  countByType,
  emptyForm,
  filterAssets,
  formOf,
  patchOf,
  projectLabel,
  projectOptions,
  saveError,
  summaryLine,
} from '@/lib/reuse';
import PromptSection from './prompt-section';

function Field({ label, children, wide }: { label: string; children: ReactNode; wide?: boolean }) {
  return (
    <label style={{ display: 'flex', flexDirection: 'column', gap: '4px', gridColumn: wide ? '1 / -1' : undefined }}>
      <span style={{ fontSize: '11px', color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.05em' }}>{label}</span>
      {children}
    </label>
  );
}

const smallButton = {
  padding: '6px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'transparent', color: 'var(--text-secondary)', fontSize: '12px', cursor: 'pointer',
  flexShrink: 0,
} as const;

const primaryButton = { ...smallButton, background: 'var(--accent)', borderColor: 'var(--accent)', color: '#fff' } as const;

const input = {
  padding: '8px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'var(--bg-surface)', color: 'var(--text-primary)', fontSize: '13px', fontFamily: 'inherit',
} as const;

const muted = { fontSize: '12px', color: 'var(--text-muted)' } as const;
const link = { color: 'var(--accent)', fontFamily: 'var(--mono)', overflowWrap: 'anywhere' } as const;
// What an entry is, in its first two lines: the rest shows when it is open
const twoLines: CSSProperties = {
  display: '-webkit-box', WebkitBoxOrient: 'vertical', WebkitLineClamp: 2, overflow: 'hidden', overflowWrap: 'anywhere',
};

function Badge({ children, color }: { children: ReactNode; color?: string }) {
  return (
    <span style={{ padding: '2px 8px', borderRadius: '10px', border: `1px solid ${color || 'var(--border-bright)'}`, color: color || 'var(--text-secondary)', fontSize: '11px' }}>{children}</span>
  );
}

function AssetEditor({ initial, saving, error, onSave, onCancel }: {
  initial: AssetForm;
  saving: boolean;
  error: string | null;
  onSave: (form: AssetForm) => void;
  onCancel: () => void;
}) {
  const [form, setForm] = useState(initial);
  const set = (key: keyof AssetForm) => (e: { target: { value: string } }) =>
    setForm(prev => ({ ...prev, [key]: e.target.value }));
  return (
    <div style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '14px 16px', marginBottom: '16px' }}>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: '12px' }}>
        <Field label="Name"><input value={form.name} onChange={set('name')} maxLength={100} style={input} /></Field>
        <Field label="Type">
          <select value={form.type} onChange={set('type')} style={input}>
            {TYPES.map(t => <option key={t} value={t}>{t}</option>)}
          </select>
        </Field>
        <Field label="Comes from (project key)"><input value={form.source_project} onChange={set('source_project')} placeholder="APX" maxLength={30} style={input} /></Field>
        <Field label="Path in its repo, or a link"><input value={form.repo_path} onChange={set('repo_path')} placeholder="src/auth.py" maxLength={500} style={input} /></Field>
        <Field label="Used by (project keys)"><input value={form.used_by} onChange={set('used_by')} placeholder="GGD, DCL" style={input} /></Field>
        <Field label="Tags (comma separated)"><input value={form.tags} onChange={set('tags')} placeholder="auth, jwt" style={input} /></Field>
        <Field label="Quality">
          <select value={form.quality_score} onChange={set('quality_score')} style={input}>
            <option value="">not rated</option>
            {[1, 2, 3, 4, 5].map(n => <option key={n} value={String(n)}>{n} · {QUALITY_LABELS[n]}</option>)}
          </select>
        </Field>
        <Field label="Last checked"><input type="date" value={form.last_validated} onChange={set('last_validated')} style={input} /></Field>
        <Field label="What it is and what it does" wide>
          <textarea value={form.description} onChange={set('description')} rows={3} maxLength={5000} style={{ ...input, resize: 'vertical' }} />
        </Field>
      </div>
      {error && <div role="alert" style={{ marginTop: '10px', color: '#EF4444', fontSize: '13px' }}>{error}</div>}
      <div style={{ display: 'flex', gap: '8px', justifyContent: 'flex-end', marginTop: '12px' }}>
        <button style={smallButton} onClick={onCancel} disabled={saving}>Cancel</button>
        <button style={{ ...primaryButton, cursor: saving ? 'wait' : 'pointer' }} onClick={() => onSave(form)} disabled={saving}>
          {saving ? 'Saving...' : 'Save'}
        </button>
      </div>
    </div>
  );
}

export default function ReusePage() {
  const [data, setData] = useState<ReuseData | null>(null); // null: nothing has loaded yet
  const [loadError, setLoadError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [type, setType] = useState('all');
  const [project, setProject] = useState('all');
  const [search, setSearch] = useState('');
  const [open, setOpen] = useState<string | null>(null);
  // null: no form; 'new': adding; otherwise the id being edited
  const [editing, setEditing] = useState<string | null>(null);
  // The entry as the form opened with it: a save sends only what changed since
  const [editBase, setEditBase] = useState<AssetForm | null>(null);
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [busy, setBusy] = useState<ReadonlySet<string>>(() => new Set());

  const latestLoad = useRef(0);
  const load = useCallback((): Promise<void> => {
    const id = ++latestLoad.current;
    return apiFetch('/api/reuse').then(
      (body: ReuseData) => {
        if (id !== latestLoad.current) return;
        setData(body);
        setLoadError(null);
      },
      (e: unknown) => {
        if (id !== latestLoad.current) return;
        console.error(e);
        setLoadError('Could not load the registry and the suggestions.');
      },
    );
  }, []);

  useEffect(() => { load(); }, [load]);

  const save = async (form: AssetForm) => {
    const isNew = editing === 'new';
    const result = isNew || !editBase ? bodyOf(form) : patchOf(editBase, form);
    if ('error' in result) { setFormError(result.error); return; }
    if (!isNew && Object.keys(result.body).length === 0) { setEditing(null); return; }
    setSaving(true);
    setFormError(null);
    try {
      await apiFetch(assetPath(isNew ? undefined : editing ?? undefined), {
        method: isNew ? 'POST' : 'PATCH',
        body: JSON.stringify(result.body),
      });
      setEditing(null);
    } catch (e) {
      console.error(e);
      const status = e instanceof ApiError ? e.status : null;
      const message = saveError(status, e instanceof ApiError ? e.detail : null);
      if (status === 404) {
        // The form closes, so the message goes where the page shows it
        setActionError(message);
        setEditing(null);
      } else {
        setFormError(message);
      }
    }
    setSaving(false);
    await load();
  };

  const remove = async (asset: ReuseAsset) => {
    if (!window.confirm(`Delete "${asset.name}" from the registry?`)) return;
    setBusy(prev => new Set(prev).add(asset.id));
    setActionError(null);
    try {
      await apiFetch(assetPath(asset.id), { method: 'DELETE' });
    } catch (e) {
      console.error(e);
      if (!(e instanceof ApiError && e.status === 404)) setActionError(`Could not delete "${asset.name}".`);
    }
    await load();
    setBusy(prev => { const next = new Set(prev); next.delete(asset.id); return next; });
  };

  const assets = data?.assets ?? [];
  const fits = new Set(filterAssets(assets, { type, project, search }));
  // One that is being edited stays, or a filter would take away what is typed in it
  const shown = assets.filter(a => fits.has(a) || a.id === editing);
  const counts = countByType(assets);
  // A filter that is set stays in its list, also once the last entry it fits is gone
  const types = TYPES.filter(t => counts[t] || t === type);
  const projects = projectOptions(assets);
  if (project !== 'all' && !projects.includes(project)) projects.push(project);
  const showAll = () => { setType('all'); setProject('all'); setSearch(''); };

  return (
    <div>
      <div style={{ marginBottom: '20px', display: 'flex', alignItems: 'flex-start', gap: '12px', flexWrap: 'wrap' }}>
        <div style={{ flex: '1 1 240px' }}>
          <h1 style={{ fontSize: '22px', fontWeight: '700', margin: '0 0 4px' }}>Reuse</h1>
          <p style={{ fontSize: '13px', color: 'var(--text-muted)', margin: 0 }}>
            Shared code, components and prompts, and where else they could go
          </p>
        </div>
        <button onClick={() => { if (!data) setLoadError(null); load(); }} style={smallButton}>Refresh</button>
        <button onClick={() => { setEditing('new'); setFormError(null); }} style={primaryButton} disabled={editing === 'new' || saving}>Add entry</button>
      </div>

      {[actionError, loadError && (data ? `${loadError} This is what the page showed last.` : `${loadError} Refresh tries again.`)].filter(Boolean).map(message => (
        <div key={message} role="alert" style={{ marginBottom: '16px', padding: '10px 14px', borderRadius: '8px', border: '1px solid #EF444460', background: '#EF444415', color: '#EF4444', fontSize: '13px' }}>
          {message}
        </div>
      ))}

      {editing === 'new' && (
        <AssetEditor initial={emptyForm()} saving={saving} error={formError} onSave={save} onCancel={() => setEditing(null)} />
      )}

      {!data ? !loadError && <div style={{ ...muted, fontSize: '13px' }}>Loading the registry and the suggestions...</div> : (
        <>
          {/* First, since these wait for an answer */}
          <SuggestionsSection suggestions={data.suggestions} reload={load} />

          <section aria-labelledby="registry-title">
            <h2 id="registry-title" style={{ fontSize: '17px', fontWeight: '700', margin: '0 0 4px' }}>Registry</h2>
            <div style={{ ...muted, lineHeight: 1.6, marginBottom: '14px' }}>
              {assets.length > 0 && <div style={{ fontSize: '13px' }}>{summaryLine(assets)}</div>}
              {checkLines(data.checks).map(line => <div key={line}>{line}</div>)}
            </div>

            {assets.length > 0 && (
              <div style={{ display: 'flex', gap: '8px', marginBottom: '14px', flexWrap: 'wrap', alignItems: 'center' }}>
                <input
                  value={search}
                  onChange={e => setSearch(e.target.value)}
                  placeholder="Search the registry"
                  aria-label="Search the registry"
                  style={{ ...input, flex: 1, minWidth: '200px' }}
                />
                <select value={type} onChange={e => setType(e.target.value)} aria-label="Type" style={input}>
                  <option value="all">any type</option>
                  {types.map(t => <option key={t} value={t}>{t} ({counts[t] ?? 0})</option>)}
                </select>
                <select value={project} onChange={e => setProject(e.target.value)} aria-label="Project" style={input}>
                  <option value="all">any project</option>
                  {projects.map(p => <option key={p} value={p}>{p}</option>)}
                </select>
              </div>
            )}

            {shown.length === 0 ? (
              <div style={{ padding: '24px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px', lineHeight: 1.6 }}>
                {assets.length === 0 ? (
                  <>
                    The registry is empty.<br />
                    Add what one project has that another could use. The known patterns, such as sign-in and billing, come in with the next hourly check.
                  </>
                ) : (
                  <>Nothing in the registry matches. <button onClick={showAll} style={{ ...smallButton, marginLeft: '8px' }}>Show all {assets.length}</button></>
                )}
              </div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
                {shown.map(a => {
                  if (editing === a.id) {
                    return <AssetEditor key={a.id} initial={editBase ?? formOf(a)} saving={saving} error={formError} onSave={save} onCancel={() => setEditing(null)} />;
                  }
                  const expanded = open === a.id;
                  const working = busy.has(a.id);
                  return (
                    <div key={a.id} style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '12px 16px' }}>
                      <div style={{ display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap', marginBottom: '4px' }}>
                        <button
                          onClick={() => setOpen(expanded ? null : a.id)}
                          aria-expanded={expanded}
                          style={{ background: 'none', border: 'none', padding: 0, color: 'var(--text-primary)', fontSize: '14px', fontWeight: '500', cursor: 'pointer', textAlign: 'left', overflowWrap: 'anywhere' }}
                        ><span aria-hidden style={{ color: 'var(--text-muted)' }}>{expanded ? '▾' : '▸'}</span> {a.name}</button>
                        <Badge>{a.type}</Badge>
                        {a.quality_score !== null && <Badge color="#10B981">{'★'.repeat(a.quality_score)} {QUALITY_LABELS[a.quality_score]}</Badge>}
                      </div>
                      <div style={{ fontSize: '13px', color: 'var(--text-secondary)', marginBottom: '6px', ...(expanded ? { whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' } : twoLines) }}>{a.description}</div>
                      <div style={{ ...muted, display: 'flex', gap: '2px 14px', flexWrap: 'wrap' }}>
                        <span>
                          {a.source_project ? <>From <span style={{ fontFamily: 'var(--mono)', color: 'var(--accent)' }}>{projectLabel(a.source_project)}</span></> : 'No source project'}
                          {a.repo_path && <> · {a.repo_url
                            ? <a href={a.repo_url} target="_blank" rel="noopener noreferrer" style={link}>{a.repo_path}</a>
                            : <span style={{ fontFamily: 'var(--mono)', overflowWrap: 'anywhere' }}>{a.repo_path}</span>}</>}
                        </span>
                        {a.found_in.length > 0 && <span>Found in {a.found_in.map(f => projectLabel(f.project)).join(', ')}</span>}
                        {(a.used_by.length > 0 || a.used_by_gone > 0) && (
                          <span>Used by {[...a.used_by.map(projectLabel), ...(a.used_by_gone > 0 ? [`${a.used_by_gone} deleted`] : [])].join(', ')}</span>
                        )}
                        {a.path_missing && <span style={{ color: '#F59E0B' }}>Not in this PC&apos;s copy of the main branch</span>}
                      </div>
                      {expanded && (
                        <div style={{ marginTop: '12px', paddingTop: '12px', borderTop: '1px solid var(--border)', overflowWrap: 'anywhere' }}>
                          {a.found_in.length > 0 && (
                            <ul style={{ margin: '0 0 10px', padding: 0, listStyle: 'none', fontSize: '12px', color: 'var(--text-secondary)' }}>
                              {a.found_in.map(f => (
                                <li key={f.project.id} style={{ display: 'flex', gap: '2px 10px', flexWrap: 'wrap', marginBottom: '6px' }}>
                                  <span style={{ fontFamily: 'var(--mono)', color: 'var(--accent)' }}>{projectLabel(f.project)}</span>
                                  {f.places.map(p => p.url
                                    ? <a key={p.path} href={p.url} target="_blank" rel="noopener noreferrer" style={{ color: 'var(--text-secondary)', fontFamily: 'var(--mono)' }}>{p.path}</a>
                                    : <span key={p.path} style={{ fontFamily: 'var(--mono)' }}>{p.path}</span>)}
                                  {f.more > 0 && <span style={{ color: 'var(--text-muted)' }}>and {f.more} more</span>}
                                </li>
                              ))}
                            </ul>
                          )}
                          <div style={{ ...muted, display: 'flex', gap: '2px 10px', flexWrap: 'wrap' }}>
                            <span>{a.last_validated ? `Last checked ${a.last_validated}` : 'Never checked'} · updated {ago(a.updated_at ?? a.created_at)}</span>
                            {a.tags.map(t => <span key={t}>#{t}</span>)}
                          </div>
                          <div style={{ display: 'flex', gap: '6px', marginTop: '10px' }}>
                            <button style={smallButton} disabled={working || saving} onClick={() => { setEditing(a.id); setEditBase(formOf(a)); setFormError(null); }}>Edit</button>
                            <button style={{ ...smallButton, cursor: working ? 'wait' : 'pointer' }} disabled={working} onClick={() => remove(a)}>Delete</button>
                          </div>
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </section>
        </>
      )}

      <PromptSection />
    </div>
  );
}
