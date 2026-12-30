'use client';
import { useCallback, useEffect, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import { api } from '@/lib/api';
import {
  type BoardTask,
  type ProjectChoice,
  PRIORITY_COLORS,
  PRIORITY_ORDER,
  countTasks,
  filterTasks,
  isBlocked,
  isFinished,
  priorityOptions,
  projectChoices,
  projectLabel,
  projectOptions,
  sortTasks,
  taskQuery,
} from '@/lib/tasks';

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

export default function TasksPage() {
  const router = useRouter();
  const [tasks, setTasks] = useState<BoardTask[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [showFinished, setShowFinished] = useState(false);
  const [showParked, setShowParked] = useState(false);
  const [project, setProject] = useState('all');
  const [priority, setPriority] = useState('all');
  const [search, setSearch] = useState('');
  const [busy, setBusy] = useState<string | null>(null);
  const [projects, setProjects] = useState<ProjectChoice[] | null>(null);

  useEffect(() => {
    api.getProjects().then(p => setProjects(projectChoices(p))).catch(console.error);
  }, []);

  // A project with a key, and the priority, are filtered by the API, so tasks past the
  // limit still show; the page filters the rest (keyless projects, search) itself
  const projectKey = projects?.find(p => p.label === project)?.key ?? null;

  // Only the newest load may change the list, so a slow older one cannot overwrite it.
  // State is set only in the promise's callbacks, after the answer arrives, never while
  // the effect that starts the load is still running.
  const latestLoad = useRef(0);
  const load = useCallback((): Promise<void> => {
    const request = ++latestLoad.current;
    const query = taskQuery({ includeFinished: showFinished, includeParked: showParked, limit: LIMIT, project: projectKey, priority });
    return api.getAllTasks(query).then(
      (result: BoardTask[]) => {
        if (request !== latestLoad.current) return;
        setTasks(result);
        setError(null);
        setLoading(false);
      },
      (e: unknown) => {
        if (request !== latestLoad.current) return;
        console.error(e);
        setError('Could not load tasks.');
        setLoading(false);
      },
    );
  }, [showFinished, showParked, projectKey, priority]);

  useEffect(() => { load(); }, [load]);

  // The newest load, so a refresh after Mark done uses the filters as they are by then
  const latestLoadFn = useRef(load);
  useEffect(() => { latestLoadFn.current = load; }, [load]);

  const setStatus = async (task: BoardTask, status: string) => {
    setBusy(task.id);
    try {
      await api.updateTask(task.project_id, task.id, { status });
      await latestLoadFn.current();
    } catch (e) {
      console.error(e);
      setError(`Could not update ${task.apex_task_id || task.title}.`);
    } finally {
      setBusy(null);
    }
  };

  const shown = sortTasks(filterTasks(tasks, { project, priority, search }));
  const counts = countTasks(filterTasks(tasks, { project, priority }));
  const projectLabels = projects
    ? projects.filter(p => showParked || !p.parked).map(p => p.label) : projectOptions(tasks);
  const toggleParked = (on: boolean) => {
    setShowParked(on);
    // Its chip goes away with the others, so a parked project can't stay picked
    if (!on && projects?.some(p => p.parked && p.label === project)) setProject('all');
  };
  const priorityLabels = Array.from(new Set([...PRIORITY_ORDER, ...priorityOptions(tasks)]));

  if (loading) return <div style={{ color: 'var(--text-muted)', fontFamily: 'var(--mono)', fontSize: '13px' }}>Loading...</div>;

  return (
    <div>
      <div style={{ marginBottom: '20px' }}>
        <h1 style={{ fontSize: '22px', fontWeight: '700', margin: '0 0 4px' }}>Tasks</h1>
        <p style={{ fontSize: '13px', color: 'var(--text-muted)', margin: 0 }}>
          Every project&apos;s tasks, most urgent first
        </p>
      </div>

      <div style={{ display: 'flex', gap: '12px', marginBottom: '20px', flexWrap: 'wrap' }}>
        <Stat label="Open" value={counts.open} />
        <Stat label="Critical" value={counts.critical} color={PRIORITY_COLORS.critical} />
        <Stat label="Blocked" value={counts.blocked} color={PRIORITY_COLORS.high} />
        {showFinished && <Stat label="Finished" value={counts.finished} color="var(--text-muted)" />}
      </div>

      {error && (
        <div style={{ marginBottom: '16px', padding: '10px 14px', borderRadius: '8px', border: '1px solid #EF444460', background: '#EF444415', color: '#EF4444', fontSize: '13px' }}>
          {error}
        </div>
      )}

      <div style={{ display: 'flex', gap: '8px', marginBottom: '10px', flexWrap: 'wrap', alignItems: 'center' }}>
        <Chip label="all projects" active={project === 'all'} onClick={() => setProject('all')} />
        {projectLabels.map(p => <Chip key={p} label={p} active={project === p} onClick={() => setProject(p)} />)}
      </div>
      <div style={{ display: 'flex', gap: '8px', marginBottom: '16px', flexWrap: 'wrap', alignItems: 'center' }}>
        <Chip label="any priority" active={priority === 'all'} onClick={() => setPriority('all')} />
        {priorityLabels.map(p => <Chip key={p} label={p} active={priority === p} onClick={() => setPriority(p)} />)}
        <input
          value={search}
          onChange={e => setSearch(e.target.value)}
          placeholder="Search tasks"
          aria-label="Search tasks"
          style={{ marginLeft: 'auto', padding: '7px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)', background: 'var(--bg-surface)', color: 'var(--text-primary)', fontSize: '13px', minWidth: '200px' }}
        />
        <label style={{ fontSize: '12px', color: 'var(--text-secondary)', display: 'flex', alignItems: 'center', gap: '6px', cursor: 'pointer' }}>
          <input type="checkbox" checked={showFinished} onChange={e => setShowFinished(e.target.checked)} />
          Show finished
        </label>
        {/* Also while the projects can't be read: a parked one may be among them */}
        {(!projects || projects.some(p => p.parked)) && (
          <label style={{ fontSize: '12px', color: 'var(--text-secondary)', display: 'flex', alignItems: 'center', gap: '6px', cursor: 'pointer' }}>
            <input type="checkbox" checked={showParked} onChange={e => toggleParked(e.target.checked)} />
            Show parked projects
          </label>
        )}
      </div>

      {tasks.length >= LIMIT && (
        <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '0 0 12px' }}>
          Showing the {LIMIT} most urgent tasks; there may be more, and the filters cover only these.
        </p>
      )}

      {shown.length === 0 ? (
        <div style={{ padding: '32px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px' }}>
          {tasks.length === 0 && project === 'all' && priority === 'all' && !showFinished ? 'No open tasks. Add one with /task KEY title in Telegram.' : 'No tasks match these filters.'}
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
          {shown.map(t => {
            const color = PRIORITY_COLORS[t.priority] || '#6B7280';
            const finished = isFinished(t);
            const blocked = isBlocked(t);
            return (
              <div key={t.id} style={{
                display: 'flex', alignItems: 'center', gap: '14px',
                background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px',
                padding: '12px 16px', opacity: finished ? 0.6 : 1,
                borderLeft: `3px solid ${color}`,
              }}>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div style={{ display: 'flex', alignItems: 'baseline', gap: '10px', marginBottom: '4px' }}>
                    <span style={{ fontSize: '11px', fontFamily: 'var(--mono)', color: 'var(--text-muted)', flexShrink: 0 }}>
                      {t.apex_task_id || '-'}
                    </span>
                    <span style={{ fontSize: '14px', fontWeight: '500', textDecoration: finished ? 'line-through' : 'none', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {t.title}
                    </span>
                  </div>
                  <div style={{ display: 'flex', gap: '10px', fontSize: '12px', color: 'var(--text-muted)', flexWrap: 'wrap' }}>
                    <button
                      onClick={() => router.push(`/dashboard/projects/${t.project.id}`)}
                      title={t.project.name}
                      style={{ background: 'none', border: 'none', padding: 0, color: 'var(--accent)', fontFamily: 'var(--mono)', fontSize: '12px', cursor: 'pointer' }}
                    >{projectLabel(t.project)}</button>
                    <span style={{ color }}>{t.priority}</span>
                    <span>{t.status ?? 'no status'}</span>
                    {t.assigned_to && <span>{t.assigned_to}</span>}
                    {blocked && (
                      <span style={{ color: PRIORITY_COLORS.high }}>
                        {t.blocked_by?.length ? `waiting on ${t.blocked_by.join(', ')}` : 'blocked'}
                      </span>
                    )}
                  </div>
                </div>
                <button
                  disabled={busy === t.id}
                  onClick={() => setStatus(t, finished ? 'open' : 'done')}
                  style={{
                    padding: '6px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
                    background: 'transparent', color: 'var(--text-secondary)', fontSize: '12px',
                    cursor: busy === t.id ? 'wait' : 'pointer', flexShrink: 0,
                  }}
                >{finished ? 'Reopen' : 'Mark done'}</button>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
