'use client';
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, api, apiFetch, type Project } from '@/lib/api';
import {
  type Decision,
  type DecisionForm,
  allDecisions,
  bodyOf,
  dayLabel,
  decisionPath,
  emptyForm,
  filterDecisions,
  formOf,
  hasOwnTitle,
  patchOf,
  projectLabel,
  projectsOf,
  saveError,
  withSaved,
  withoutDeleted,
} from '@/lib/decisions';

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

function Field({ label, children, wide }: { label: string; children: ReactNode; wide?: boolean }) {
  return (
    <label style={{ display: 'flex', flexDirection: 'column', gap: '4px', gridColumn: wide ? '1 / -1' : undefined }}>
      <span style={{ fontSize: '11px', color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.05em' }}>{label}</span>
      {children}
    </label>
  );
}

const nameOf = (d: Decision) => `${d.ref ?? 'this one'} on ${projectLabel(d.project)} (${d.title})`;

function Editor({ initial, projects, about, saving, error, onSave, onCancel }: {
  initial: DecisionForm;
  projects: Project[] | null; // null: the project can't be changed here
  about: string | null;
  saving: boolean;
  error: string | null;
  onSave: (form: DecisionForm) => void;
  onCancel: () => void;
}) {
  const [form, setForm] = useState(initial);
  const set = (key: keyof DecisionForm) => (e: { target: { value: string } }) =>
    setForm(prev => ({ ...prev, [key]: e.target.value }));
  return (
    <div style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '14px 16px', marginBottom: '16px' }}>
      {about && <div style={{ fontSize: '13px', color: 'var(--text-secondary)', marginBottom: '12px' }}>{about}</div>}
      {/* Off while it is saved: what is typed then would be in neither the request nor the form after it */}
      <fieldset disabled={saving} style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: '12px', border: 'none', margin: 0, padding: 0, minWidth: 0 }}>
        {projects && (
          <Field label="Project">
            <select value={form.project_id} onChange={set('project_id')} style={input}>
              <option value="">Pick one</option>
              {projects.map(p => <option key={p.id} value={p.id}>{projectLabel(p)} · {p.name}</option>)}
            </select>
          </Field>
        )}
        <Field label="What was decided" wide>
          <textarea value={form.decision_made} onChange={set('decision_made')} rows={2} maxLength={5000} style={{ ...input, resize: 'vertical' }} />
        </Field>
        <Field label="Why" wide>
          <textarea value={form.rationale} onChange={set('rationale')} rows={2} maxLength={5000} style={{ ...input, resize: 'vertical' }} />
        </Field>
        <Field label="What would reopen it (optional)" wide><input value={form.revisit_trigger} onChange={set('revisit_trigger')} maxLength={2000} style={input} /></Field>
        <Field label="Also considered, one per line (optional)" wide>
          <textarea value={form.options_considered} onChange={set('options_considered')} rows={2} style={{ ...input, resize: 'vertical' }} />
        </Field>
        <Field label="What it was about (optional)" wide>
          <textarea value={form.context} onChange={set('context')} rows={2} maxLength={5000} style={{ ...input, resize: 'vertical' }} />
        </Field>
        <Field label="Title (optional)"><input value={form.title} onChange={set('title')} maxLength={200} placeholder="Its first sentence" style={input} /></Field>
        <Field label="Decided by"><input value={form.made_by} onChange={set('made_by')} maxLength={100} placeholder="The project's owner" style={input} /></Field>
        <Field label="Date"><input type="date" value={form.date} onChange={set('date')} style={input} /></Field>
      </fieldset>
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

function Line({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div style={{ marginTop: '8px' }}>
      <span style={{ color: 'var(--text-muted)' }}>{label}: </span>{children}
    </div>
  );
}

// What the form is open for: a new decision, one that takes another's place, or a correction
type Editing = { kind: 'new' } | { kind: 'replace' | 'edit'; decision: Decision; base: DecisionForm };

export default function DecisionsPage() {
  const [decisions, setDecisions] = useState<Decision[]>([]);
  const [projects, setProjects] = useState<Project[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [project, setProject] = useState('all');
  const [replaced, setReplaced] = useState(false);
  const [search, setSearch] = useState('');
  const [open, setOpen] = useState<string | null>(null);
  const [editing, setEditing] = useState<Editing | null>(null);
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  const latestLoad = useRef(0);
  const load = useCallback((): Promise<void> => {
    const id = ++latestLoad.current;
    return Promise.all([allDecisions(apiFetch), api.getProjects()]).then(
      ([found, all]: [Decision[], Project[]]) => {
        if (id !== latestLoad.current) return;
        setDecisions(found);
        setProjects([...all].sort((a, b) => projectLabel(a).localeCompare(projectLabel(b))));
        setLoadError(null);
        setLoading(false);
      },
      (e: unknown) => {
        if (id !== latestLoad.current) return;
        console.error(e);
        setLoadError('Could not load the decisions.');
        setLoading(false);
      },
    );
  }, []);

  useEffect(() => { load(); }, [load]);

  const start = (next: Editing | null) => {
    setEditing(next);
    setFormError(null);
    if (next) window.scrollTo({ top: 0, behavior: 'smooth' }); // where the form is
  };

  const save = async (form: DecisionForm) => {
    if (!editing) return;
    const edit = editing.kind === 'edit' ? editing : null;
    const result = edit ? patchOf(edit.base, form) : bodyOf(form, editing.kind === 'replace' ? editing.decision.ref : null);
    if ('error' in result) { setFormError(result.error); return; }
    if (edit && Object.keys(result.body).length === 0) { start(null); return; }
    setSaving(true);
    setFormError(null);
    try {
      const saved: Decision = await apiFetch(decisionPath(edit?.decision.id), {
        method: edit ? 'PATCH' : 'POST',
        body: JSON.stringify(result.body),
      });
      setDecisions(prev => withSaved(prev, saved));
      setActionError(null);
      setEditing(null);
      await load();
    } catch (e) {
      console.error(e);
      // The form stays open with what was typed. It may be stored though: the list under it shows whether it is
      setFormError(saveError(e instanceof ApiError ? e.status : null, e instanceof ApiError ? e.detail : null));
      await load();
    }
    setSaving(false);
  };

  const remove = async (d: Decision) => {
    const again = d.replaces.length ? ` ${d.replaces.join(', ')} will stand again.` : '';
    if (!window.confirm(`Delete ${d.ref ?? 'this decision'} (${d.title})? This is for one logged by mistake.${d.replaced_by ? '' : again}`)) return;
    setBusy(d.id);
    setActionError(null);
    try {
      await apiFetch(decisionPath(d.id), { method: 'DELETE' });
      setDecisions(prev => withoutDeleted(prev, d));
    } catch (e) {
      console.error(e);
      if (!(e instanceof ApiError && e.status === 404)) setActionError(`Could not delete ${d.ref ?? 'the decision'}.`);
    }
    await load();
    setBusy(null);
  };

  if (loading) return <div style={{ color: 'var(--text-muted)', fontFamily: 'var(--mono)', fontSize: '13px' }}>Loading...</div>;

  const shown = filterDecisions(decisions, { project, search, replaced });
  const named = projectsOf(decisions);
  const editor = editing && (
    <Editor
      key={editing.kind === 'new' ? 'new' : `${editing.kind}-${editing.decision.id}`}
      initial={editing.kind === 'new' ? emptyForm(project === 'all' ? '' : project) : editing.base}
      projects={editing.kind === 'new' ? projects : null}
      about={editing.kind === 'new' ? null : editing.kind === 'edit'
        ? `Correcting how ${nameOf(editing.decision)} is written down. If it was decided otherwise, cancel and use Decide otherwise.`
        : `Takes the place of ${nameOf(editing.decision)}. That one stays in the journal, marked as replaced.`}
      saving={saving} error={formError} onSave={save} onCancel={() => start(null)}
    />
  );

  return (
    <div>
      <div style={{ marginBottom: '20px', display: 'flex', alignItems: 'flex-start', gap: '12px' }}>
        <div style={{ flex: 1 }}>
          <h1 style={{ fontSize: '22px', fontWeight: '700', margin: '0 0 4px' }}>Decisions</h1>
          <p style={{ fontSize: '13px', color: 'var(--text-muted)', margin: 0 }}>
            What was decided on each project and why, so it isn&apos;t opened again without a new reason
          </p>
        </div>
        <button onClick={() => load()} style={smallButton}>Refresh</button>
        <button onClick={() => start({ kind: 'new' })} style={primaryButton} disabled={editing !== null}>Log a decision</button>
      </div>

      {[actionError, loadError].filter(Boolean).map(message => (
        <div key={message} role="alert" style={{ marginBottom: '16px', padding: '10px 14px', borderRadius: '8px', border: '1px solid #EF444460', background: '#EF444415', color: '#EF4444', fontSize: '13px' }}>
          {message}
        </div>
      ))}

      {/* Above the list, never in it: a filter or a refresh must not take away what is being typed */}
      {editor}

      <div style={{ display: 'flex', gap: '8px', marginBottom: '16px', flexWrap: 'wrap', alignItems: 'center' }}>
        <Chip label="all projects" active={project === 'all'} onClick={() => setProject('all')} />
        {named.map(p => (
          <Chip key={p.id} label={projectLabel(p)} active={project === p.id} onClick={() => setProject(p.id)} />
        ))}
        <label style={{ fontSize: '12px', color: 'var(--text-secondary)', display: 'flex', alignItems: 'center', gap: '6px', marginLeft: 'auto' }}>
          <input type="checkbox" checked={replaced} onChange={e => setReplaced(e.target.checked)} />
          Show replaced ones
        </label>
        <input
          value={search}
          onChange={e => setSearch(e.target.value)}
          placeholder="Search the decisions"
          aria-label="Search the decisions"
          style={{ ...input, minWidth: '200px', padding: '7px 12px' }}
        />
      </div>

      {loadError && shown.length === 0 ? null : shown.length === 0 ? (
        <div style={{ padding: '32px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px', lineHeight: 1.6 }}>
          {decisions.length === 0 ? (
            <>
              No decisions yet.<br />
              Log one here, or in Telegram: /decide APX what was decided because why.
            </>
          ) : 'No decision matches.'}
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
          {shown.map(d => {
            const expanded = open === d.id;
            return (
              <div key={d.id} style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '12px 16px', opacity: d.replaced_by ? 0.65 : 1 }}>
                <button
                  onClick={() => setOpen(expanded ? null : d.id)}
                  aria-expanded={expanded}
                  style={{ background: 'none', border: 'none', padding: 0, color: 'var(--text-primary)', fontSize: '14px', fontWeight: '500', cursor: 'pointer', textAlign: 'left', overflowWrap: 'anywhere' }}
                >{d.title}</button>
                <div style={{ display: 'flex', gap: '10px', fontSize: '12px', color: 'var(--text-muted)', flexWrap: 'wrap', marginTop: '4px' }}>
                  <span style={{ fontFamily: 'var(--mono)', color: 'var(--accent)' }}>{projectLabel(d.project)}</span>
                  <span style={{ fontFamily: 'var(--mono)' }}>{d.ref ?? 'no ID yet'}</span>
                  <span>{dayLabel(d.date)}</span>
                  {d.made_by && <span>by {d.made_by}</span>}
                  {d.replaced_by && <span>replaced by {d.replaced_by}</span>}
                </div>
                {expanded && (
                  <div style={{ marginTop: '12px', paddingTop: '4px', borderTop: '1px solid var(--border)', fontSize: '13px', color: 'var(--text-secondary)', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>
                    {(hasOwnTitle(d) || d.title.length < d.decision_made.length) && <Line label="Decided">{d.decision_made}</Line>}
                    <Line label="Why">{d.rationale}</Line>
                    {d.revisit_trigger && <Line label="Reopen if">{d.revisit_trigger}</Line>}
                    {d.options_considered.length > 0 && <Line label="Also considered">{d.options_considered.join('; ')}</Line>}
                    {d.context && <Line label="What it was about">{d.context}</Line>}
                    {d.replaces.length > 0 && <Line label="Took the place of">{d.replaces.join(', ')}</Line>}
                    <div style={{ display: 'flex', gap: '6px', flexWrap: 'wrap', marginTop: '12px' }}>
                      {!d.replaced_by && d.ref && (
                        <button style={smallButton} disabled={editing !== null} onClick={() => start({ kind: 'replace', decision: d, base: emptyForm(d.project.id) })}>Decide otherwise</button>
                      )}
                      <button style={smallButton} disabled={editing !== null} onClick={() => start({ kind: 'edit', decision: d, base: formOf(d) })}>Correct</button>
                      <button style={{ ...smallButton, cursor: busy === d.id ? 'wait' : 'pointer' }} disabled={busy !== null || editing !== null} onClick={() => remove(d)}>Delete</button>
                    </div>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
