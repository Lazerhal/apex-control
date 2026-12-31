'use client';
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import { ApiError, apiFetch } from '@/lib/api';
import { SEVERITY_COLORS, ago } from '@/lib/findings';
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
} from '@/lib/reuse';
import PromptSection from './prompt-section';

function Chip({ label, active, onClick }: { label: string; active: boolean; onClick: () => void }) {
  return (
    <button onClick={onClick} aria-pressed={active} style={{
      padding: '6px 14px', borderRadius: '20px', border: '1px solid',
      borderColor: active ? 'var(--accent)' : 'var(--border-bright)',
      background: active ? 'var(--accent)' : 'transparent',
      color: active ? '#fff' : 'var(--text-secondary)',
      fontSize: '12px', cursor: 'pointer', fontWeight: active ? '600' : '400',
    }}>{label}</button>
  );
}

function Stat({ label, value, color }: { label: string; value: number; color?: string }) {
  return (
    <div style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '14px 18px', minWidth: '110px' }}>
      <div style={{ fontSize: '22px', fontWeight: '700', fontFamily: 'var(--mono)', color: color || 'var(--text-primary)' }}>{value}</div>
      <div style={{ fontSize: '11px', color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.05em' }}>{label}</div>
    </div>
  );
}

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
  const router = useRouter();
  const [data, setData] = useState<ReuseData>({ assets: [], checks: [], suggestions: [] });
  const [loading, setLoading] = useState(true);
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
        setLoading(false);
      },
      (e: unknown) => {
        if (id !== latestLoad.current) return;
        console.error(e);
        setLoadError('Could not load the reuse registry.');
        setLoading(false);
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

  const shown = filterAssets(data.assets, { type, project, search });
  const counts = countByType(data.assets);
  const projects = projectOptions(data.assets);
  const types = TYPES.filter(t => counts[t]);
  const filtered = type !== 'all' || project !== 'all' || search.trim() !== '';

  if (loading) return <div style={{ color: 'var(--text-muted)', fontFamily: 'var(--mono)', fontSize: '13px' }}>Loading...</div>;

  return (
    <div>
      <div style={{ marginBottom: '20px', display: 'flex', alignItems: 'flex-start', gap: '12px' }}>
        <div style={{ flex: 1 }}>
          <h1 style={{ fontSize: '22px', fontWeight: '700', margin: '0 0 4px' }}>Reuse</h1>
          <p style={{ fontSize: '13px', color: 'var(--text-muted)', margin: 0 }}>
            Shared code, components and prompts, and where else they could go
          </p>
        </div>
        <button onClick={() => load()} style={smallButton}>Refresh</button>
        <button onClick={() => { setEditing('new'); setFormError(null); }} style={primaryButton} disabled={editing === 'new' || saving}>Add entry</button>
      </div>

      <div style={{ display: 'flex', gap: '12px', marginBottom: '20px', flexWrap: 'wrap' }}>
        <Stat label="Entries" value={data.assets.length} />
        <Stat label="In several projects" value={data.assets.filter(a => a.found_in.length > 1).length} color="#F59E0B" />
        <Stat label="In use elsewhere" value={data.assets.filter(a => a.used_by.length > 0).length} color="#10B981" />
        <Stat label="Suggestions" value={data.suggestions.length} color="#8B5CF6" />
      </div>

      {data.checks.length > 0 && (
        <div style={{ margin: '-8px 0 20px', fontSize: '12px', color: 'var(--text-muted)', lineHeight: 1.6 }}>
          {checkLines(data.checks).map(line => <div key={line}>{line}</div>)}
        </div>
      )}

      {[actionError, loadError].filter(Boolean).map(message => (
        <div key={message} role="alert" style={{ marginBottom: '16px', padding: '10px 14px', borderRadius: '8px', border: '1px solid #EF444460', background: '#EF444415', color: '#EF4444', fontSize: '13px' }}>
          {message}
        </div>
      ))}

      {editing === 'new' && (
        <AssetEditor initial={emptyForm()} saving={saving} error={formError} onSave={save} onCancel={() => setEditing(null)} />
      )}

      {data.suggestions.length > 0 && (
        <div style={{ marginBottom: '24px' }}>
          <h2 style={{ fontSize: '14px', fontWeight: '600', margin: '0 0 10px' }}>Oracle&apos;s suggestions</h2>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
            {data.suggestions.map(s => (
              <div key={s.id} style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '10px 16px', borderLeft: `3px solid ${SEVERITY_COLORS[s.severity] || '#6B7280'}` }}>
                <div style={{ fontSize: '13px', fontWeight: '500', marginBottom: '3px' }}>{s.title}</div>
                <div style={{ fontSize: '12px', color: 'var(--text-secondary)', marginBottom: '4px', overflowWrap: 'anywhere' }}>{s.suggested_action || s.rationale}</div>
                <div style={{ display: 'flex', gap: '10px', fontSize: '12px', color: 'var(--text-muted)' }}>
                  <span style={{ fontFamily: 'var(--mono)', color: 'var(--accent)' }}>{s.project.key || s.project.apex_id}</span>
                  <span>{s.severity}</span>
                  <span>{ago(s.generated_at ?? s.created_at)}</span>
                  <button onClick={() => router.push('/dashboard/findings')} style={{ background: 'none', border: 'none', padding: 0, color: 'var(--accent)', fontSize: '12px', cursor: 'pointer' }}>Mark on Findings</button>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      <div style={{ display: 'flex', gap: '8px', marginBottom: '10px', flexWrap: 'wrap', alignItems: 'center' }}>
        <Chip label="any type" active={type === 'all'} onClick={() => setType('all')} />
        {Array.from(new Set([...types, ...(type === 'all' ? [] : [type])])).map(t => (
          <Chip key={t} label={`${t} (${counts[t] ?? 0})`} active={type === t} onClick={() => setType(t)} />
        ))}
      </div>
      <div style={{ display: 'flex', gap: '8px', marginBottom: '16px', flexWrap: 'wrap', alignItems: 'center' }}>
        <Chip label="all projects" active={project === 'all'} onClick={() => setProject('all')} />
        {Array.from(new Set([...projects, ...(project === 'all' ? [] : [project])])).map(p => (
          <Chip key={p} label={p} active={project === p} onClick={() => setProject(p)} />
        ))}
        <input
          value={search}
          onChange={e => setSearch(e.target.value)}
          placeholder="Search the registry"
          aria-label="Search the registry"
          style={{ ...input, marginLeft: 'auto', minWidth: '200px', padding: '7px 12px' }}
        />
      </div>

      {loadError && shown.length === 0 ? null : shown.length === 0 ? (
        <div style={{ padding: '32px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px', lineHeight: 1.6 }}>
          {data.assets.length === 0 ? (
            <>
              The registry is empty.<br />
              Add what one project has that another could use. The known patterns, such as sign-in and billing, come in with the next hourly check.
            </>
          ) : filtered ? 'Nothing in the registry matches.' : 'Nothing to show.'}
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
                <div style={{ display: 'flex', alignItems: 'flex-start', gap: '12px' }}>
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <div style={{ display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap', marginBottom: '4px' }}>
                      <button
                        onClick={() => setOpen(expanded ? null : a.id)}
                        aria-expanded={expanded}
                        style={{ background: 'none', border: 'none', padding: 0, color: 'var(--text-primary)', fontSize: '14px', fontWeight: '500', cursor: 'pointer', textAlign: 'left' }}
                      >{a.name}</button>
                      <Badge>{a.type}</Badge>
                      {a.quality_score !== null && <Badge color="#10B981">{'★'.repeat(a.quality_score)} {QUALITY_LABELS[a.quality_score]}</Badge>}
                    </div>
                    <div style={{ display: 'flex', gap: '10px', fontSize: '12px', color: 'var(--text-muted)', flexWrap: 'wrap', alignItems: 'center' }}>
                      {a.source_project
                        ? <span>from <span style={{ fontFamily: 'var(--mono)', color: 'var(--accent)' }}>{projectLabel(a.source_project)}</span></span>
                        : <span>no source project</span>}
                      {a.repo_path && (a.repo_url
                        ? <a href={a.repo_url} target="_blank" rel="noopener noreferrer" style={{ color: 'var(--accent)', fontFamily: 'var(--mono)', overflowWrap: 'anywhere' }}>{a.repo_path}</a>
                        : <span style={{ fontFamily: 'var(--mono)', overflowWrap: 'anywhere' }}>{a.repo_path}</span>)}
                      {a.path_missing && <span style={{ color: '#F59E0B' }}>not in this PC&apos;s copy of the main branch</span>}
                      {a.found_in.length > 0 && <span>found in {a.found_in.map(f => projectLabel(f.project)).join(', ')}</span>}
                      {a.used_by.length > 0 && <span>used by {a.used_by.map(projectLabel).join(', ')}</span>}
                      {a.used_by_gone > 0 && <span>+{a.used_by_gone} deleted</span>}
                      {a.tags.map(t => <span key={t}>#{t}</span>)}
                    </div>
                  </div>
                  <div style={{ display: 'flex', gap: '6px', flexShrink: 0 }}>
                    <button style={smallButton} disabled={working || saving} onClick={() => { setEditing(a.id); setEditBase(formOf(a)); setFormError(null); }}>Edit</button>
                    <button style={{ ...smallButton, cursor: working ? 'wait' : 'pointer' }} disabled={working} onClick={() => remove(a)}>Delete</button>
                  </div>
                </div>
                {expanded && (
                  <div style={{ marginTop: '12px', paddingTop: '12px', borderTop: '1px solid var(--border)', fontSize: '13px', color: 'var(--text-secondary)', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>
                    {a.description}
                    {a.found_in.length > 0 && (
                      <ul style={{ margin: '10px 0 0', padding: 0, listStyle: 'none', whiteSpace: 'normal', fontSize: '12px' }}>
                        {a.found_in.map(f => (
                          <li key={f.project.id} style={{ display: 'flex', gap: '10px', flexWrap: 'wrap', marginBottom: '4px' }}>
                            <span style={{ fontFamily: 'var(--mono)', color: 'var(--accent)' }}>{projectLabel(f.project)}</span>
                            {f.places.map(p => p.url
                              ? <a key={p.path} href={p.url} target="_blank" rel="noopener noreferrer" style={{ color: 'var(--text-secondary)', fontFamily: 'var(--mono)' }}>{p.path}</a>
                              : <span key={p.path} style={{ fontFamily: 'var(--mono)' }}>{p.path}</span>)}
                            {f.more > 0 && <span style={{ color: 'var(--text-muted)' }}>and {f.more} more</span>}
                          </li>
                        ))}
                      </ul>
                    )}
                    <div style={{ marginTop: '8px', fontSize: '11px', color: 'var(--text-muted)' }}>
                      {a.last_validated ? `Last checked ${a.last_validated}` : 'Never checked'} · updated {ago(a.updated_at ?? a.created_at)}
                    </div>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      <PromptSection />
    </div>
  );
}
