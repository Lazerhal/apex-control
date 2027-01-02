'use client';
import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, apiFetch } from '@/lib/api';
import {
  type Approval,
  type ApproveAnswer,
  type ControlState,
  type Group,
  type Step,
  type ActionLevel,
  GROUP_LABELS,
  GROUP_ORDER,
  LEVEL_COLORS,
  STATUS_COLORS,
  actionText,
  ago,
  approveLabel,
  levelLabel,
  canDecide,
  countApprovals,
  decidedBy,
  decisionError,
  approveBody,
  decisionPath,
  filterApprovals,
  secondsLeft,
  sortApprovals,
  summary,
} from '@/lib/approvals';

// The API's own maximum; the page says so when the list may be cut off
const LIMIT = 500;
// Requests arrive and expire on their own, so the list refreshes itself this often
const REFRESH_MS = 30_000;

const GROUPS: { value: Group | 'all'; label: string }[] = [
  ...GROUP_ORDER.map(g => ({ value: g, label: GROUP_LABELS[g] })),
  { value: 'all', label: 'all' },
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
const goodButton = { ...smallButton, borderColor: '#10B98180', color: '#10B981' } as const;
const dangerButton = { ...smallButton, borderColor: '#EF444480', color: '#EF4444' } as const;

// A confirm code this page was given, kept only in memory and only until its window ends
type Code = { code: string; expiresAt: string };

export default function ApprovalsPage() {
  const [approvals, setApprovals] = useState<Approval[]>([]);
  const [control, setControl] = useState<ControlState | null>(null);
  const [loading, setLoading] = useState(true);
  // Kept apart so a later refresh that works never hides a failed decision
  const [loadError, setLoadError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  // Each load takes a number; only the newest one's answer is used, so a slow older answer
  // (from the timer, Refresh or a decision) never overwrites a newer list
  const latestLoad = useRef(0);
  const [group, setGroup] = useState<Group | 'all'>('waiting');
  const [search, setSearch] = useState('');
  const [open, setOpen] = useState<string | null>(null);
  // The request whose Reject was pressed once and now asks for a reason and a second press
  const [rejecting, setRejecting] = useState<string | null>(null);
  const [rejectNote, setRejectNote] = useState('');
  // The requests with a decision in flight, each on its own, so one finishing never frees another
  const [busy, setBusy] = useState<ReadonlySet<string>>(() => new Set());
  const [codes, setCodes] = useState<Record<string, Code>>({});
  const [pauseBusy, setPauseBusy] = useState(false);
  const [levels, setLevels] = useState<ActionLevel[]>([]);
  const [now, setNow] = useState(() => Date.now());

  // State is set only in the promise's callbacks, after the answers arrive
  const load = useCallback((): Promise<void> => {
    const id = ++latestLoad.current;
    return Promise.allSettled([
      apiFetch(`/api/approvals?limit=${LIMIT}`),
      apiFetch('/api/control'),
      apiFetch('/api/approvals/levels'),
    ]).then(([list, state, levelList]) => {
      if (id !== latestLoad.current) return;
      if (list.status === 'fulfilled') setApprovals(list.value as Approval[]);
      else console.error(list.reason);
      if (state.status === 'fulfilled') setControl(state.value as ControlState);
      else console.error(state.reason);
      // The levels are a reference below the list: without them the page still works
      if (levelList.status === 'fulfilled') setLevels(levelList.value as ActionLevel[]);
      else console.error(levelList.reason);
      const problems = [
        list.status === 'rejected' ? 'Could not load approval requests.' : null,
        state.status === 'rejected' ? 'Could not check whether APEX is paused.' : null,
      ].filter(Boolean);
      setLoadError(problems.length ? problems.join(' ') : null);
      setNow(Date.now());
    }).finally(() => {
      if (id === latestLoad.current) setLoading(false);
    });
  }, []);

  useEffect(() => {
    load();
    const timer = setInterval(() => {
      if (document.visibilityState === 'visible') load();
    }, REFRESH_MS);
    return () => clearInterval(timer);
  }, [load]);

  // While a confirm window is open, count it down each second; when it ends, forget the code
  // and reload, so the request shows as waiting again
  const confirming = Object.keys(codes).length > 0;
  const codesRef = useRef(codes);
  useEffect(() => { codesRef.current = codes; }, [codes]);
  useEffect(() => {
    if (!confirming) return;
    const timer = setInterval(() => {
      const moment = Date.now();
      setNow(moment);
      const ended = Object.entries(codesRef.current).filter(([, c]) => secondsLeft(c.expiresAt, moment) === 0);
      if (ended.length) {
        const gone = new Set(ended.map(([id]) => id));
        setCodes(prev => Object.fromEntries(Object.entries(prev).filter(([id]) => !gone.has(id))));
        load();
      }
    }, 1000);
    return () => clearInterval(timer);
  }, [confirming, load]);

  const setBusyFor = (id: string, on: boolean) => setBusy(prev => {
    const next = new Set(prev);
    if (on) next.add(id);
    else next.delete(id);
    return next;
  });

  const forgetCode = (id: string) => setCodes(prev => {
    const next = { ...prev };
    delete next[id];
    return next;
  });

  const decide = async (req: Approval, step: Step, body?: object) => {
    setBusyFor(req.id, true);
    setActionError(null);
    try {
      const answer: ApproveAnswer = await apiFetch(decisionPath(req, step), {
        method: 'POST',
        body: body ? JSON.stringify(body) : undefined,
      });
      if (step === 'approve' && answer.confirm_code && answer.confirm_expires_at) {
        const code = answer.confirm_code, expiresAt = answer.confirm_expires_at;
        setCodes(prev => ({ ...prev, [req.id]: { code, expiresAt } }));
      } else {
        forgetCode(req.id);
      }
      if (step === 'reject') setRejecting(null);
    } catch (e) {
      console.error(e);
      setActionError(decisionError(req.key, step, e instanceof ApiError ? e.status : null,
        e instanceof ApiError ? e.detail : null));
      // A confirm the API refused ends the window. One that never reached it may not have:
      // the code is kept, and goes once the request is no longer waiting for it
      if (step === 'confirm' && e instanceof ApiError) forgetCode(req.id);
    }
    // The buttons come back at once: the reload below can take a while, and the 60 seconds
    // to confirm keep running meanwhile
    setBusyFor(req.id, false);
    // Reload either way: a 409 means the request moved on
    void load();
  };

  const togglePause = async () => {
    if (!control) return;
    setPauseBusy(true);
    setActionError(null);
    try {
      setControl(await apiFetch(control.paused ? '/api/control/resume' : '/api/control/pause', { method: 'POST' }));
    } catch (e) {
      console.error(e);
      const status = e instanceof ApiError ? e.status : null;
      setActionError(status === 403 ? 'Only the owner may resume APEX.' : `Could not ${control.paused ? 'resume' : 'pause'} APEX.`);
    }
    await load();
    setPauseBusy(false);
  };

  const shown = sortApprovals(filterApprovals(approvals, { group, search }));
  const counts = countApprovals(approvals);

  if (loading) return <div style={{ color: 'var(--text-muted)', fontFamily: 'var(--mono)', fontSize: '13px' }}>Loading...</div>;

  return (
    <div>
      <div style={{ marginBottom: '20px', display: 'flex', alignItems: 'flex-start', gap: '12px' }}>
        <div style={{ flex: 1 }}>
          <h1 style={{ fontSize: '22px', fontWeight: '700', margin: '0 0 4px' }}>Approvals</h1>
          <p style={{ fontSize: '13px', color: 'var(--text-muted)', margin: 0 }}>
            What APEX is waiting for you to decide, and what it did on its own. Each action type has a level:
            L1 APEX suggests and you act, L2 you approve, L3 you approve and then confirm within 60 seconds,
            L4 automatic and listed in the morning brief.
          </p>
        </div>
        <button onClick={() => load()} style={smallButton}>Refresh</button>
      </div>

      {control && (
        <div style={{
          marginBottom: '20px', padding: '12px 16px', borderRadius: '10px', display: 'flex', alignItems: 'center', gap: '12px',
          border: `1px solid ${control.paused ? '#F59E0B60' : 'var(--border)'}`,
          background: control.paused ? '#F59E0B15' : 'var(--bg-surface)',
        }}>
          <div style={{ flex: 1, fontSize: '13px' }}>
            {control.paused ? (
              <>
                <strong style={{ color: '#F59E0B' }}>APEX is paused</strong>
                {control.reason && <span style={{ color: 'var(--text-secondary)' }}> ({control.reason})</span>}
                <span style={{ color: 'var(--text-muted)' }}>. No new builds, no overnight batch, nothing approved automatically.</span>
              </>
            ) : (
              <span style={{ color: 'var(--text-secondary)' }}>APEX is running. Pausing stops new builds, the overnight batch and automatic approvals; running work finishes.</span>
            )}
          </div>
          <button disabled={pauseBusy} onClick={togglePause} aria-pressed={control.paused}
            style={{ ...(control.paused ? goodButton : smallButton), cursor: pauseBusy ? 'wait' : 'pointer' }}>
            {control.paused ? 'Resume' : 'Pause'}
          </button>
        </div>
      )}

      <div style={{ display: 'flex', gap: '12px', marginBottom: '20px', flexWrap: 'wrap' }}>
        <Stat label="Waiting for you" value={counts.waiting} color={STATUS_COLORS.pending} />
        <Stat label="L3 waiting (confirm)" value={counts.confirmWaiting} color={LEVEL_COLORS.L3} />
        <Stat label="Done automatically" value={counts.automatic} color={LEVEL_COLORS.L4} />
        <Stat label="Approved" value={counts.approved} color={STATUS_COLORS.approved} />
        <Stat label="Rejected" value={counts.rejected} color="var(--text-muted)" />
      </div>

      {[actionError, loadError].filter(Boolean).map(message => (
        <div key={message} role="alert" style={{ marginBottom: '16px', padding: '10px 14px', borderRadius: '8px', border: '1px solid #EF444460', background: '#EF444415', color: '#EF4444', fontSize: '13px' }}>
          {message}
        </div>
      ))}

      <div style={{ display: 'flex', gap: '8px', marginBottom: '16px', flexWrap: 'wrap', alignItems: 'center' }}>
        {GROUPS.map(g => <Chip key={g.value} label={g.label} active={group === g.value} onClick={() => setGroup(g.value)} />)}
        <input
          value={search}
          onChange={e => setSearch(e.target.value)}
          placeholder="Search requests"
          aria-label="Search requests"
          style={{ marginLeft: 'auto', padding: '7px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)', background: 'var(--bg-surface)', color: 'var(--text-primary)', fontSize: '13px', minWidth: '200px' }}
        />
      </div>

      {approvals.length >= LIMIT && (
        <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '0 0 12px' }}>
          Showing the waiting requests and the newest others, {LIMIT} in all.
        </p>
      )}

      {loadError && approvals.length === 0 ? null : shown.length === 0 ? (
        <div style={{ padding: '32px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px' }}>
          {approvals.length === 0 ? 'No approval requests yet. Parts of APEX file them when they need your yes.'
            : group === 'waiting' && !search ? 'Nothing is waiting for you.' : 'No approval requests match these filters.'}
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
          {shown.map(req => {
            const color = STATUS_COLORS[req.status] || '#6B7280';
            const expanded = open === req.id;
            // A code is only good while the request waits for it
            const code = req.status === 'awaiting_confirm' ? codes[req.id] : undefined;
            const left = code ? secondsLeft(code.expiresAt, now) : 0;
            const isBusy = busy.has(req.id);
            const waitingElsewhere = req.status === 'awaiting_confirm' && !code;
            return (
              <div key={req.id} style={{
                background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px',
                padding: '12px 16px', borderLeft: `3px solid ${color}`,
              }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: '14px', flexWrap: 'wrap' }}>
                  <button
                    onClick={() => setOpen(expanded ? null : req.id)}
                    aria-expanded={expanded}
                    style={{ flex: 1, minWidth: '240px', background: 'none', border: 'none', padding: 0, textAlign: 'left', cursor: 'pointer', color: 'inherit' }}
                  >
                    <div style={{ display: 'flex', alignItems: 'baseline', gap: '10px', marginBottom: '4px' }}>
                      <span style={{ fontSize: '12px', fontFamily: 'var(--mono)', color: 'var(--text-secondary)', flexShrink: 0 }}>{req.key}</span>
                      <span style={{ fontSize: '14px', fontWeight: '500', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                        {req.title}
                      </span>
                    </div>
                    <div style={{ display: 'flex', gap: '10px', fontSize: '12px', color: 'var(--text-muted)', flexWrap: 'wrap' }}>
                      <span style={{ color: LEVEL_COLORS[req.level] || 'var(--text-muted)' }}>{levelLabel(req.level)}</span>
                      <span style={{ color }}>{req.status.replace('_', ' ')}</span>
                      <span>{req.type}</span>
                      <span>from {req.requested_by}</span>
                      {req.project_key && <span>{req.project_key}</span>}
                      <span title={req.created_at}>{ago(req.created_at, now)}</span>
                    </div>
                  </button>
                  {code && left > 0 ? (
                    <>
                      <span style={{ fontSize: '12px', color: '#EF4444' }}>L3: confirm within {left}s</span>
                      <button disabled={isBusy} onClick={() => decide(req, 'confirm', { code: code.code })}
                        style={{ ...dangerButton, cursor: isBusy ? 'wait' : 'pointer' }}>Confirm {req.key}</button>
                    </>
                  ) : waitingElsewhere ? (
                    <span style={{ fontSize: '12px', color: 'var(--text-muted)' }}>
                      Waiting for its confirm code where it was approved ({secondsLeft(req.confirm_expires_at, now)}s)
                    </span>
                  ) : null}
                  {/* Reject stays open while a request waits for its confirm code too */}
                  {canDecide(req) && (rejecting === req.id ? (
                    <>
                      <input
                        value={rejectNote}
                        onChange={e => setRejectNote(e.target.value)}
                        placeholder="Reason (optional)"
                        aria-label={`Reason for rejecting ${req.key}`}
                        maxLength={2000}
                        style={{ padding: '6px 10px', borderRadius: '7px', border: '1px solid var(--border-bright)', background: 'var(--bg-base)', color: 'var(--text-primary)', fontSize: '12px', width: '180px' }}
                      />
                      <button disabled={isBusy} onClick={() => decide(req, 'reject', rejectNote.trim() ? { note: rejectNote.trim() } : undefined)}
                        style={dangerButton}>Yes, reject</button>
                      <button onClick={() => setRejecting(null)} style={smallButton}>Keep</button>
                    </>
                  ) : (
                    <>
                      {req.status === 'pending' && (
                        <button disabled={isBusy} onClick={() => decide(req, 'approve', approveBody(req))}
                          style={{ ...goodButton, cursor: isBusy ? 'wait' : 'pointer' }}>
                          {approveLabel(req.level)}
                        </button>
                      )}
                      <button disabled={isBusy} onClick={() => { setRejecting(req.id); setRejectNote(''); }}
                        style={{ ...smallButton, cursor: isBusy ? 'wait' : 'pointer' }}>Reject</button>
                    </>
                  ))}
                </div>
                {!expanded && req.description && (
                  <p style={{ margin: '6px 0 0', fontSize: '12px', color: 'var(--text-secondary)' }}>{summary(req.description)}</p>
                )}
                {expanded && (
                  <div style={{ marginTop: '12px', paddingTop: '12px', borderTop: '1px solid var(--border)', fontSize: '13px' }}>
                    <p style={{ margin: '0 0 10px', whiteSpace: 'pre-wrap', color: 'var(--text-secondary)', lineHeight: 1.5 }}>{req.description}</p>
                    <div style={{ fontSize: '11px', color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.05em', marginBottom: '4px' }}>Proposed action</div>
                    <pre style={{ margin: '0 0 10px', padding: '10px', borderRadius: '7px', background: 'var(--bg-base)', fontSize: '12px', whiteSpace: 'pre-wrap', overflowX: 'auto' }}>
                      {actionText(req.proposed_action)}
                    </pre>
                    <div style={{ display: 'grid', gridTemplateColumns: 'max-content minmax(0, 1fr)', gap: '4px 14px', fontSize: '12px', fontFamily: 'var(--mono)' }}>
                      <span style={{ color: 'var(--text-muted)' }}>level</span><span>{levelLabel(req.level)}{req.level === 'L1' ? ' (you act on it; APEX does not)' : ''}</span>
                      {req.undo && <><span style={{ color: 'var(--text-muted)' }}>undo</span><span style={{ whiteSpace: 'pre-wrap' }}>{req.undo}</span></>}
                      {req.outcome && <><span style={{ color: 'var(--text-muted)' }}>outcome</span><span>{req.outcome}</span></>}
                      <span style={{ color: 'var(--text-muted)' }}>created</span><span>{new Date(req.created_at).toLocaleString()}</span>
                      {req.expires_at && <><span style={{ color: 'var(--text-muted)' }}>expires</span><span>{new Date(req.expires_at).toLocaleString()}</span></>}
                      {req.decided_by && <><span style={{ color: 'var(--text-muted)' }}>decided by</span><span>{decidedBy(req.decided_by)}</span></>}
                      {req.responded_at && <><span style={{ color: 'var(--text-muted)' }}>decided</span><span>{new Date(req.responded_at).toLocaleString()}</span></>}
                      {req.response_note && <><span style={{ color: 'var(--text-muted)' }}>note</span><span style={{ whiteSpace: 'pre-wrap' }}>{req.response_note}</span></>}
                    </div>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {levels.length > 0 && (
        <div style={{ marginTop: '28px' }}>
          <h2 style={{ fontSize: '15px', fontWeight: '600', margin: '0 0 4px' }}>Levels by action type</h2>
          <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '0 0 10px' }}>
            From the master plan. A failure or a correction drops a type back one level; after a clean record
            Austin offers to move it up, which only you can do (/promote in Telegram).
          </p>
          <div style={{ border: '1px solid var(--border)', borderRadius: '10px', overflowX: 'auto' }}>
            <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '12px' }}>
              <thead>
                <tr style={{ background: 'var(--bg-surface)', color: 'var(--text-muted)', textAlign: 'left' }}>
                  <th style={cell}>Type</th><th style={cell}>Level now</th><th style={cell}>Plan</th><th style={cell}>Clean runs</th>
                </tr>
              </thead>
              <tbody>
                {levels.map(row => (
                  <tr key={row.type} style={{ borderTop: '1px solid var(--border)' }}>
                    <td style={{ ...cell, fontFamily: 'var(--mono)' }}>{row.type}</td>
                    <td style={{ ...cell, color: LEVEL_COLORS[row.level] || 'inherit' }} title={row.reason ?? undefined}>{levelLabel(row.level)}</td>
                    <td style={cell}>{row.table_level}{row.fixed ? ', fixed' : ''}</td>
                    <td style={cell}>{row.fixed || row.level === 'L4' ? '—' : `${row.clean_runs} of ${row.promote_after}`}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}

const cell = { padding: '7px 12px', fontWeight: 'normal' } as const;
