'use client';
import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, apiFetch } from '@/lib/api';
import {
  type ChangeRequest,
  type StatusGroup,
  GROUP_LABELS,
  GROUP_ORDER,
  STATUS_COLORS,
  ago,
  canCancel,
  canHide,
  cancelError,
  cancelPath,
  countRequests,
  filterRequests,
  hideError,
  hidePath,
  prLabel,
  projectOptions,
  requestQuery,
  safePrUrl,
  sortRequests,
  summary,
} from '@/lib/forge';

// The API's own maximum; the page says so when the list may be cut off
const LIMIT = 500;
// The worker moves requests along on its own, so the list refreshes itself this often
const REFRESH_MS = 30_000;

const GROUPS: { value: StatusGroup | 'all'; label: string }[] = [
  { value: 'all', label: 'all' },
  ...GROUP_ORDER.map(g => ({ value: g, label: GROUP_LABELS[g] })),
];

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

const smallButton = {
  padding: '6px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'transparent', color: 'var(--text-secondary)', fontSize: '12px', cursor: 'pointer',
  flexShrink: 0,
} as const;

export default function ForgePage() {
  const [requests, setRequests] = useState<ChangeRequest[]>([]);
  const [loading, setLoading] = useState(true);
  // Kept apart so a later refresh that works never hides a failed cancel
  const [loadError, setLoadError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  // Each load takes a number; only the newest one's answer is used, so a slow older answer
  // (from the timer, Refresh or a cancel) never overwrites a newer list
  const latestLoad = useRef(0);
  const [group, setGroup] = useState<StatusGroup | 'all'>('all');
  const [project, setProject] = useState('all');
  const [search, setSearch] = useState('');
  const [showHidden, setShowHidden] = useState(false);
  const [open, setOpen] = useState<string | null>(null);
  // The request whose Cancel was pressed once and now asks to be confirmed
  const [confirming, setConfirming] = useState<string | null>(null);
  // The requests whose cancel, hide or unhide is in flight, each on its own, so one finishing never frees another
  const [busy, setBusy] = useState<ReadonlySet<string>>(() => new Set());

  // State is set only in the promise's callbacks, after the answer arrives
  const load = useCallback((): Promise<void> => {
    const id = ++latestLoad.current;
    return apiFetch(`/api/change-requests${requestQuery({ limit: LIMIT, includeHidden: showHidden })}`)
      .then((data: ChangeRequest[]) => {
        if (id !== latestLoad.current) return;
        setRequests(data);
        setLoadError(null);
      })
      .catch(e => {
        if (id !== latestLoad.current) return;
        console.error(e);
        setLoadError('Could not load change requests.');
      })
      .finally(() => {
        if (id === latestLoad.current) setLoading(false);
      });
  }, [showHidden]);

  useEffect(() => {
    load();
    const timer = setInterval(() => {
      if (document.visibilityState === 'visible') load();
    }, REFRESH_MS);
    return () => clearInterval(timer);
  }, [load]);

  // The newest load, so a refresh after an action uses Show hidden as it is by then
  const latestLoadFn = useRef(load);
  useEffect(() => { latestLoadFn.current = load; }, [load]);

  const act = async (cr: ChangeRequest, path: string, failed: (status: number | null) => string) => {
    setBusy(prev => new Set(prev).add(cr.id));
    setConfirming(null);
    setActionError(null);
    try {
      await apiFetch(path, { method: 'POST' });
    } catch (e) {
      console.error(e);
      setActionError(failed(e instanceof ApiError ? e.status : null));
    }
    // Reload either way: a 409 means the request moved on
    await latestLoadFn.current();
    setBusy(prev => {
      const next = new Set(prev);
      next.delete(cr.id);
      return next;
    });
  };
  const cancel = (cr: ChangeRequest) => act(cr, cancelPath(cr), status => cancelError(cr.key, status));
  const setHidden = (cr: ChangeRequest, hide: boolean) =>
    act(cr, hidePath(cr, hide), status => hideError(cr.key, hide, status));

  const shown = sortRequests(filterRequests(requests, { group, project, search }));
  const counts = countRequests(requests);

  if (loading) return <div style={{ color: 'var(--text-muted)', fontFamily: 'var(--mono)', fontSize: '13px' }}>Loading...</div>;

  return (
    <div>
      <div style={{ marginBottom: '20px', display: 'flex', alignItems: 'flex-start', gap: '12px' }}>
        <div style={{ flex: 1 }}>
          <h1 style={{ fontSize: '22px', fontWeight: '700', margin: '0 0 4px' }}>Forge</h1>
          <p style={{ fontSize: '13px', color: 'var(--text-muted)', margin: 0 }}>
            Change requests from queue to merged PR, waiting for review first
          </p>
        </div>
        <button onClick={() => load()} style={smallButton}>Refresh</button>
      </div>

      <div style={{ display: 'flex', gap: '12px', marginBottom: '20px', flexWrap: 'wrap' }}>
        <Stat label="Waiting for review" value={counts.review} color={STATUS_COLORS.review} />
        <Stat label="Approved, to merge" value={counts.merge} color={STATUS_COLORS.approved} />
        <Stat label="Queued or building" value={counts.active} color={STATUS_COLORS.building} />
        <Stat label="Failed" value={counts.failed} color={STATUS_COLORS.failed} />
        <Stat label="Finished" value={counts.finished} color="var(--text-muted)" />
      </div>

      {[actionError, loadError].filter(Boolean).map(message => (
        <div key={message} role="alert" style={{ marginBottom: '16px', padding: '10px 14px', borderRadius: '8px', border: '1px solid #EF444460', background: '#EF444415', color: '#EF4444', fontSize: '13px' }}>
          {message}
        </div>
      ))}

      <div style={{ display: 'flex', gap: '8px', marginBottom: '10px', flexWrap: 'wrap', alignItems: 'center' }}>
        {GROUPS.map(g => <Chip key={g.value} label={g.label} active={group === g.value} onClick={() => setGroup(g.value)} />)}
      </div>
      <div style={{ display: 'flex', gap: '8px', marginBottom: '16px', flexWrap: 'wrap', alignItems: 'center' }}>
        <Chip label="all projects" active={project === 'all'} onClick={() => setProject('all')} />
        {projectOptions(requests).map(p => <Chip key={p} label={p} active={project === p} onClick={() => setProject(p)} />)}
        <input
          value={search}
          onChange={e => setSearch(e.target.value)}
          placeholder="Search requests"
          aria-label="Search requests"
          style={{ marginLeft: 'auto', padding: '7px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)', background: 'var(--bg-surface)', color: 'var(--text-primary)', fontSize: '13px', minWidth: '200px' }}
        />
        <label style={{ fontSize: '12px', color: 'var(--text-secondary)', display: 'flex', alignItems: 'center', gap: '6px', cursor: 'pointer' }}>
          <input type="checkbox" checked={showHidden} onChange={e => setShowHidden(e.target.checked)} />
          Show hidden
        </label>
      </div>

      {requests.length >= LIMIT && (
        <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '0 0 12px' }}>
          Showing the newest {LIMIT} requests.
        </p>
      )}

      {loadError && requests.length === 0 ? null : shown.length === 0 ? (
        <div style={{ padding: '32px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px' }}>
          {requests.length === 0 ? 'No change requests to show. Start one with /forge KEY request in Telegram.' : 'No change requests match these filters.'}
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
          {shown.map(cr => {
            const color = STATUS_COLORS[cr.status] || '#6B7280';
            const pr = safePrUrl(cr.pr_url);
            const expanded = open === cr.id;
            return (
              <div key={cr.id} style={{
                background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px',
                padding: '12px 16px', opacity: cr.hidden_at ? 0.6 : 1, borderLeft: `3px solid ${color}`,
              }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: '14px', flexWrap: 'wrap' }}>
                  <button
                    onClick={() => setOpen(expanded ? null : cr.id)}
                    aria-expanded={expanded}
                    style={{ flex: '1 1 240px', minWidth: 0, background: 'none', border: 'none', padding: 0, textAlign: 'left', cursor: 'pointer', color: 'inherit' }}
                  >
                    <div style={{ display: 'flex', alignItems: 'baseline', gap: '10px', marginBottom: '4px' }}>
                      <span style={{ fontSize: '12px', fontFamily: 'var(--mono)', color: 'var(--text-secondary)', flexShrink: 0 }}>{cr.key}</span>
                      <span style={{ fontSize: '14px', fontWeight: '500', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                        {summary(cr.text)}
                      </span>
                    </div>
                    <div style={{ display: 'flex', gap: '10px', fontSize: '12px', color: 'var(--text-muted)', flexWrap: 'wrap' }}>
                      <span style={{ color }}>{cr.status}</span>
                      <span>{cr.model}</span>
                      <span title={cr.created_at}>{ago(cr.created_at)}</span>
                      {cr.turns_used > 0 && <span>{cr.turns_used} turns</span>}
                      {cr.hidden_at && <span>hidden</span>}
                    </div>
                  </button>
                  {pr && (
                    <a href={pr} target="_blank" rel="noopener noreferrer"
                      style={{ fontSize: '12px', fontFamily: 'var(--mono)', color: 'var(--accent)', flexShrink: 0 }}
                    >{prLabel(cr)}</a>
                  )}
                  {canCancel(cr) && (confirming === cr.id ? (
                    <>
                      <span style={{ fontSize: '12px', color: 'var(--text-secondary)' }}>Cancel {cr.key}?</span>
                      <button disabled={busy.has(cr.id)} onClick={() => cancel(cr)}
                        style={{ ...smallButton, borderColor: '#EF444480', color: '#EF4444' }}>Yes, cancel</button>
                      <button onClick={() => setConfirming(null)} style={smallButton}>Keep</button>
                    </>
                  ) : (
                    <button disabled={busy.has(cr.id)} onClick={() => setConfirming(cr.id)}
                      style={{ ...smallButton, cursor: busy.has(cr.id) ? 'wait' : 'pointer' }}>Cancel</button>
                  ))}
                  {(cr.hidden_at || canHide(cr)) && (
                    <button disabled={busy.has(cr.id)} onClick={() => setHidden(cr, !cr.hidden_at)}
                      title={cr.hidden_at ? 'Back into the lists and counts' : 'Out of the lists and counts; nothing is deleted'}
                      style={{ ...smallButton, cursor: busy.has(cr.id) ? 'wait' : 'pointer' }}>{cr.hidden_at ? 'Unhide' : 'Hide'}</button>
                  )}
                </div>
                {expanded && (
                  <div style={{ marginTop: '12px', paddingTop: '12px', borderTop: '1px solid var(--border)', fontSize: '13px' }}>
                    <p style={{ margin: '0 0 10px', whiteSpace: 'pre-wrap', color: 'var(--text-secondary)', lineHeight: 1.5 }}>{cr.text}</p>
                    <div style={{ display: 'grid', gridTemplateColumns: 'max-content minmax(0, 1fr)', gap: '4px 14px', fontSize: '12px', fontFamily: 'var(--mono)' }}>
                      <span style={{ color: 'var(--text-muted)' }}>project</span><span>{cr.project_key}</span>
                      <span style={{ color: 'var(--text-muted)' }}>requested by</span><span>{cr.requested_by}</span>
                      {cr.branch && <><span style={{ color: 'var(--text-muted)' }}>branch</span><span>{cr.branch}</span></>}
                      <span style={{ color: 'var(--text-muted)' }}>created</span><span>{new Date(cr.created_at).toLocaleString()}</span>
                      {cr.finished_at && <><span style={{ color: 'var(--text-muted)' }}>finished</span><span>{new Date(cr.finished_at).toLocaleString()}</span></>}
                    </div>
                    {cr.error && (
                      <pre style={{ margin: '10px 0 0', padding: '10px', borderRadius: '7px', background: '#EF444415', color: '#EF4444', fontSize: '12px', whiteSpace: 'pre-wrap', overflowX: 'auto' }}>
                        {cr.error}
                      </pre>
                    )}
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
