'use client';
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import { ApiError, api, apiFetch } from '@/lib/api';
import {
  type Finding,
  type FindingsCheck,
  type ProjectChoice,
  SEVERITY_COLORS,
  STATUS_COLORS,
  ago,
  checkLines,
  checkProblem,
  countFindings,
  filterFindings,
  findingQuery,
  isClosed,
  markActions,
  markError,
  markPath,
  projectChoices,
  projectLabel,
  projectOptions,
  severityOptions,
  sortFindings,
  statusOf,
  typeOptions,
} from '@/lib/findings';
import DailySection from './daily-section';
import FrictionSection from './friction-section';

// The API's own maximum; the page says so when the list may be cut off
const LIMIT = 500;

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

function Detail({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div style={{ marginBottom: '10px' }}>
      <div style={{ fontSize: '11px', color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.05em', marginBottom: '3px' }}>{label}</div>
      <div style={{ fontSize: '13px', color: 'var(--text-secondary)', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{children}</div>
    </div>
  );
}

const smallButton = {
  padding: '6px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'transparent', color: 'var(--text-secondary)', fontSize: '12px', cursor: 'pointer',
  flexShrink: 0,
} as const;

export default function FindingsPage() {
  const router = useRouter();
  const [findings, setFindings] = useState<Finding[]>([]);
  const [loading, setLoading] = useState(true);
  // Kept apart so a later load that works never hides a failed mark
  const [loadError, setLoadError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [showClosed, setShowClosed] = useState(false);
  const [showParked, setShowParked] = useState(false);
  const [project, setProject] = useState('all');
  const [severity, setSeverity] = useState('all');
  const [type, setType] = useState('all');
  const [search, setSearch] = useState('');
  const [open, setOpen] = useState<string | null>(null);
  // The findings being marked, each on its own, so one finishing never frees another
  const [busy, setBusy] = useState<ReadonlySet<string>>(() => new Set());
  const [projects, setProjects] = useState<ProjectChoice[] | null>(null);
  // The hourly findings check, so an empty list says when it last looked (null: not loaded)
  const [check, setCheck] = useState<FindingsCheck | null>(null);
  const [checkError, setCheckError] = useState(false);

  useEffect(() => {
    api.getProjects().then(p => setProjects(projectChoices(p))).catch(console.error);
  }, []);

  // A project with a key, and the severity, are filtered by the API, so findings past the
  // limit still show; the page filters the rest (keyless projects, type, search) itself
  const projectKey = projects?.find(p => p.label === project)?.key ?? null;

  // Each load takes a number; only the newest one's answer is used, so a slow older answer
  // never overwrites a newer list. State is set only in the promise's callbacks.
  // The check is read again with every load (Refresh, a mark, a filter), newest answer only
  const latestCheck = useRef(0);
  const loadCheck = useCallback((): void => {
    const id = ++latestCheck.current;
    apiFetch('/api/findings/check').then(
      (data: FindingsCheck) => {
        if (id !== latestCheck.current) return;
        setCheck(data);
        setCheckError(false);
      },
      (e: unknown) => {
        if (id !== latestCheck.current) return;
        console.error(e);
        // An older answer is no longer known to hold: never show it as current
        setCheck(null);
        setCheckError(true);
      },
    );
  }, []);

  const latestLoad = useRef(0);
  // The loads that ended, well or not: the daily list is read again after each
  const [loads, setLoads] = useState(0);
  const load = useCallback((): Promise<void> => {
    loadCheck();
    const id = ++latestLoad.current;
    const query = findingQuery({ includeClosed: showClosed, includeParked: showParked, limit: LIMIT, project: projectKey, severity });
    return apiFetch(`/api/findings${query}`).then(
      (data: Finding[]) => {
        if (id !== latestLoad.current) return;
        setFindings(data);
        setLoadError(null);
        setLoading(false);
        setLoads(n => n + 1);
      },
      (e: unknown) => {
        if (id !== latestLoad.current) return;
        console.error(e);
        setLoadError('Could not load findings.');
        setLoading(false);
        setLoads(n => n + 1);
      },
    );
  }, [showClosed, showParked, projectKey, severity, loadCheck]);

  useEffect(() => { load(); }, [load]);

  // The newest load, so a refresh after marking uses the filters as they are by then
  const latestLoadFn = useRef(load);
  useEffect(() => { latestLoadFn.current = load; }, [load]);

  const mark = async (finding: Finding, status: string) => {
    setBusy(prev => new Set(prev).add(finding.id));
    setActionError(null);
    try {
      await apiFetch(markPath(finding), { method: 'PATCH', body: JSON.stringify({ status }) });
    } catch (e) {
      console.error(e);
      setActionError(markError(finding.title, e instanceof ApiError ? e.status : null));
    }
    // Reload either way: a 404 means the finding is gone
    await latestLoadFn.current();
    setBusy(prev => {
      const next = new Set(prev);
      next.delete(finding.id);
      return next;
    });
  };

  const shown = sortFindings(filterFindings(findings, { project, severity, type, search }));
  const counts = countFindings(filterFindings(findings, { project, severity, type }));
  const projectLabels = projects
    ? projects.filter(p => showParked || !p.parked).map(p => p.label) : projectOptions(findings);
  const toggleParked = (on: boolean) => {
    setShowParked(on);
    // Its chip goes away with the others, so a parked project can't stay picked
    if (!on && projects?.some(p => p.parked && p.label === project)) setProject('all');
  };
  const types = typeOptions(findings);
  const filtered = project !== 'all' || severity !== 'all' || type !== 'all' || search.trim() !== '';
  // The empty, unfiltered page tells the check itself; every other view gets a warning line
  // when the check could not be read or did not finish
  const emptyAll = findings.length === 0 && !filtered;
  const checkNote = emptyAll ? null
    : checkError ? 'Could not read when the findings check last ran, so this list may be out of date; Refresh tries again.'
      : checkProblem(check);

  if (loading) return <div style={{ color: 'var(--text-muted)', fontFamily: 'var(--mono)', fontSize: '13px' }}>Loading...</div>;

  return (
    <div>
      <div style={{ marginBottom: '20px', display: 'flex', alignItems: 'flex-start', gap: '12px' }}>
        <div style={{ flex: 1 }}>
          <h1 style={{ fontSize: '22px', fontWeight: '700', margin: '0 0 4px' }}>Findings</h1>
          <p style={{ fontSize: '13px', color: 'var(--text-muted)', margin: 0 }}>
            Oracle&apos;s recommendations for every project, most severe first
          </p>
        </div>
        <button onClick={() => load()} style={smallButton}>Refresh</button>
      </div>

      <DailySection loads={loads} />

      <div style={{ display: 'flex', gap: '12px', marginBottom: '20px', flexWrap: 'wrap' }}>
        <Stat label="Open" value={counts.open} />
        <Stat label="New" value={counts.new} color={STATUS_COLORS.new} />
        <Stat label="Critical or high" value={counts.urgent} color={SEVERITY_COLORS.high} />
        {showClosed && <Stat label="Closed" value={counts.closed} color="var(--text-muted)" />}
      </div>

      {[actionError, loadError].filter(Boolean).map(message => (
        <div key={message} role="alert" style={{ marginBottom: '16px', padding: '10px 14px', borderRadius: '8px', border: '1px solid #EF444460', background: '#EF444415', color: '#EF4444', fontSize: '13px' }}>
          {message}
        </div>
      ))}

      <div style={{ display: 'flex', gap: '8px', marginBottom: '10px', flexWrap: 'wrap', alignItems: 'center' }}>
        <Chip label="all projects" active={project === 'all'} onClick={() => setProject('all')} />
        {projectLabels.map(p => <Chip key={p} label={p} active={project === p} onClick={() => setProject(p)} />)}
      </div>
      <div style={{ display: 'flex', gap: '8px', marginBottom: '10px', flexWrap: 'wrap', alignItems: 'center' }}>
        <Chip label="any severity" active={severity === 'all'} onClick={() => setSeverity('all')} />
        {severityOptions(findings).map(s => <Chip key={s} label={s} active={severity === s} onClick={() => setSeverity(s)} />)}
      </div>
      <div style={{ display: 'flex', gap: '8px', marginBottom: '16px', flexWrap: 'wrap', alignItems: 'center' }}>
        {(types.length > 0 || type !== 'all') && (
          <>
            <Chip label="any type" active={type === 'all'} onClick={() => setType('all')} />
            {Array.from(new Set([...types, ...(type === 'all' ? [] : [type])])).map(t => (
              <Chip key={t} label={t} active={type === t} onClick={() => setType(t)} />
            ))}
          </>
        )}
        <input
          value={search}
          onChange={e => setSearch(e.target.value)}
          placeholder="Search findings"
          aria-label="Search findings"
          style={{ marginLeft: 'auto', padding: '7px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)', background: 'var(--bg-surface)', color: 'var(--text-primary)', fontSize: '13px', minWidth: '200px' }}
        />
        <label style={{ fontSize: '12px', color: 'var(--text-secondary)', display: 'flex', alignItems: 'center', gap: '6px', cursor: 'pointer' }}>
          <input type="checkbox" checked={showClosed} onChange={e => setShowClosed(e.target.checked)} />
          Show rejected and done
        </label>
        {/* Also while the projects can't be read: a parked one may be among them */}
        {(!projects || projects.some(p => p.parked)) && (
          <label style={{ fontSize: '12px', color: 'var(--text-secondary)', display: 'flex', alignItems: 'center', gap: '6px', cursor: 'pointer' }}>
            <input type="checkbox" checked={showParked} onChange={e => toggleParked(e.target.checked)} />
            Show parked projects
          </label>
        )}
      </div>

      {findings.length >= LIMIT && (
        <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '0 0 12px' }}>
          Showing the {LIMIT} most severe findings; there may be more, and the filters cover only these.
        </p>
      )}

      {checkNote && !(loadError && shown.length === 0) && (
        <div role="status" style={{ marginBottom: '12px', padding: '10px 14px', borderRadius: '8px', border: '1px solid #F59E0B60', background: '#F59E0B15', color: '#F59E0B', fontSize: '13px' }}>
          {checkNote}
        </div>
      )}

      {/* A failed load says nothing about what the filters match: only its error shows */}
      {loadError && shown.length === 0 ? null : shown.length === 0 ? (
        <div style={{ padding: '32px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px', lineHeight: 1.6 }}>
          {emptyAll ? (
            check ? (
              <>
                {showClosed ? 'No findings at all.' : 'No open findings.'}<br />
                {checkLines(check).map(line => <span key={line}>{line}<br /></span>)}
              </>
            ) : checkError ? (
              <>
                No findings yet.<br />
                Could not read when the findings check last ran; Refresh tries again.
              </>
            ) : (
              <>
                No findings yet.<br />
                Sentry errors, Plausible traffic and PostHog&apos;s app funnel become findings each hour once they are set up. Oracle looks at everything else each morning at 6:30.
              </>
            )
          ) : filtered ? 'No findings match these filters.' : 'No findings to show.'}
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
          {shown.map(f => {
            const color = SEVERITY_COLORS[f.severity] || '#6B7280';
            const status = statusOf(f);
            const closed = isClosed(f);
            const expanded = open === f.id;
            const working = busy.has(f.id);
            return (
              <div key={f.id} style={{
                background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px',
                padding: '12px 16px', opacity: closed ? 0.6 : 1, borderLeft: `3px solid ${color}`,
              }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: '14px', flexWrap: 'wrap' }}>
                  <div style={{ flex: '1 1 240px', minWidth: 0 }}>
                    <button
                      onClick={() => setOpen(expanded ? null : f.id)}
                      aria-expanded={expanded}
                      style={{ background: 'none', border: 'none', padding: 0, margin: '0 0 4px', color: 'var(--text-primary)', fontSize: '14px', fontWeight: '500', cursor: 'pointer', textAlign: 'left', maxWidth: '100%', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', display: 'block', textDecoration: closed ? 'line-through' : 'none' }}
                    >{f.title}</button>
                    <div style={{ display: 'flex', gap: '10px', fontSize: '12px', color: 'var(--text-muted)', flexWrap: 'wrap' }}>
                      <button
                        onClick={() => router.push(`/dashboard/projects/${f.project.id}`)}
                        title={f.project.name}
                        style={{ background: 'none', border: 'none', padding: 0, color: 'var(--accent)', fontFamily: 'var(--mono)', fontSize: '12px', cursor: 'pointer' }}
                      >{projectLabel(f.project)}</button>
                      <span style={{ color }}>{f.severity}</span>
                      <span>{f.type}</span>
                      <span style={{ color: STATUS_COLORS[status] || 'var(--text-muted)' }}>{status}</span>
                      <span>{ago(f.generated_at ?? f.created_at)}</span>
                    </div>
                  </div>
                  <div style={{ display: 'flex', gap: '6px', flexWrap: 'wrap', justifyContent: 'flex-end' }}>
                    {markActions(f).map(a => (
                      <button
                        key={a.status}
                        disabled={working}
                        onClick={() => mark(f, a.status)}
                        style={{ ...smallButton, cursor: working ? 'wait' : 'pointer' }}
                      >{a.label}</button>
                    ))}
                  </div>
                </div>
                {expanded && (
                  <div style={{ marginTop: '12px', paddingTop: '12px', borderTop: '1px solid var(--border)' }}>
                    <Detail label="Why">{f.rationale}</Detail>
                    {f.supporting_signals && f.supporting_signals.length > 0 && (
                      <Detail label="Signals">
                        <ul style={{ margin: 0, paddingLeft: '18px' }}>
                          {f.supporting_signals.map((s, n) => <li key={n}>{s}</li>)}
                        </ul>
                      </Detail>
                    )}
                    {f.suggested_action && <Detail label="Suggested action">{f.suggested_action}</Detail>}
                    {f.expected_benefit && <Detail label="Expected benefit">{f.expected_benefit}</Detail>}
                    {f.estimated_effort && <Detail label="Effort">{f.estimated_effort}</Detail>}
                    {f.reviewed_at && <Detail label="Last marked">{ago(f.reviewed_at)}</Detail>}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      <FrictionSection projects={projects} project={projectKey} label={project} showParked={showParked} />
    </div>
  );
}
