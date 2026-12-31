'use client';
import { type CSSProperties, useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, apiFetch } from '@/lib/api';
import { type ProjectChoice, SEVERITY_COLORS, ago } from '@/lib/findings';
import {
  FIRST_SHOWN,
  type FrictionItem,
  type FrictionLog,
  KINDS,
  closeHint,
  frictionActions,
  frictionCount,
  frictionError,
  frictionFormError,
  frictionPath,
  frictionPayload,
  frictionProject,
  kindLabel,
  loggedMessage,
  splitAgain,
  splitPath,
} from '@/lib/friction';

const button: CSSProperties = {
  padding: '6px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'transparent', color: 'var(--text-secondary)', fontSize: '12px', cursor: 'pointer',
  flexShrink: 0,
};

const field: CSSProperties = {
  padding: '7px 10px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'var(--bg-surface)', color: 'var(--text-primary)', fontSize: '13px',
};

const muted: CSSProperties = { fontSize: '12px', color: 'var(--text-muted)' };

function failure(what: string, e: unknown): string {
  console.error(e);
  return e instanceof ApiError ? frictionError(what, e.status, e.detail) : frictionError(what, null, null);
}

// Oracle's friction log (src/friction.py): what keeps getting in the way, and a line to add to it.
// label: the project the page is filtered by, or all; project: its key, null when it has none;
// showParked: the page's "Show parked projects"
export default function FrictionSection({ projects, project, label, showParked }: { projects: ProjectChoice[] | null; project: string | null; label: string; showParked: boolean }) {
  const [showClosed, setShowClosed] = useState(false);
  const path = frictionPath({ includeClosed: showClosed, includeParked: showParked, label });
  // The last list, and what was asked for: one for other filters is never shown under these. It
  // stays when a later load fails
  const [loaded, setLoaded] = useState<{ path: string; log: FrictionLog | null; failed: boolean } | null>(null);
  const log = loaded?.path === path ? loaded.log : null;
  const loadFailed = loaded?.path === path && loaded.failed;
  // What the last button or the form did, good or bad. split: the call that undoes it when a
  // report was counted for an older one, by its words alone, so it may be the wrong one
  const [said, setSaid] = useState<{ ok: boolean; text: string; split?: string | null } | null>(null);
  const [showAll, setShowAll] = useState(false);
  const [open, setOpen] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [picked, setPicked] = useState('');
  const [kind, setKind] = useState('annoyance');
  const [text, setText] = useState('');

  // Only the newest load's answer is used, so a slow older one never overwrites it
  const latestLoad = useRef(0);
  const load = useCallback((): Promise<void> => {
    const id = ++latestLoad.current;
    return apiFetch(path).then(
      (data: FrictionLog) => {
        if (id === latestLoad.current) setLoaded({ path, log: data, failed: false });
      },
      (e: unknown) => {
        console.error(e);
        if (id !== latestLoad.current) return;
        setLoaded(prev => ({ path, log: prev?.path === path ? prev.log : null, failed: true }));
      },
    );
  }, [path]);

  useEffect(() => { load(); }, [load]);

  // The newest load, so a refresh after a change uses the filters as they are by then
  const latestLoadFn = useRef(load);
  useEffect(() => { latestLoadFn.current = load; }, [load]);

  // One change at a time, then the list again, whether it worked or not. undo: the split it calls
  const change = async (what: string, call: () => Promise<{ ok: boolean; text: string; split?: string | null } | null>, undo?: string) => {
    setBusy(true);
    setSaid(null);
    try {
      setSaid(await call());
    } catch (e) {
      setSaid({ ok: false, text: failure(what, e), split: undo && splitAgain(undo, e instanceof ApiError ? e.status : null) });
    }
    await latestLoadFn.current();
    setBusy(false);
  };

  const mark = (item: FrictionItem, status: string) => change('mark it', async () => {
    await apiFetch(`/api/friction/${item.ref}`, { method: 'PATCH', body: JSON.stringify({ status }) });
    return null;
  });

  const split = (undo: string) => change('split it off', async () => {
    const made: FrictionItem = await apiFetch(undo, { method: 'POST' });
    return { ok: true, text: `An item of its own now: ${made.title}` };
  }, undo);

  const keys = (projects ?? []).filter(p => p.key).map(p => p.key as string);
  // The project the page is filtered by, unless another was picked here
  const chosen = picked || project || '';

  const add = () => {
    const form = { project: chosen, text, kind };
    const problem = frictionFormError(form);
    if (problem) {
      setSaid({ ok: false, text: problem });
      return;
    }
    change('log it', async () => {
      const answer = await apiFetch('/api/friction', { method: 'POST', body: JSON.stringify(frictionPayload(form)) });
      // Not what was typed while this one was on its way
      setText(now => (now === text ? '' : now));
      return { ok: true, text: loggedMessage(answer), split: splitPath(answer) };
    });
  };

  const items = log?.items ?? [];
  const shown = showAll ? items : items.slice(0, FIRST_SHOWN);

  return (
    <section aria-labelledby="friction-title" style={{ marginTop: '36px' }}>
      <div style={{ display: 'flex', alignItems: 'flex-start', gap: '12px', marginBottom: '14px', flexWrap: 'wrap' }}>
        <div style={{ flex: 1, minWidth: '240px' }}>
          <h2 id="friction-title" style={{ fontSize: '17px', fontWeight: '700', margin: '0 0 4px' }}>Friction log</h2>
          <p style={{ fontSize: '13px', color: 'var(--text-muted)', margin: 0 }}>
            What keeps getting in the way: what you log here or with /friction, and by itself errors
            that repeat, requests you keep turning down, alerts and known issues
          </p>
        </div>
        <label style={{ fontSize: '12px', color: 'var(--text-secondary)', display: 'flex', alignItems: 'center', gap: '6px', cursor: 'pointer' }}>
          <input type="checkbox" checked={showClosed} onChange={e => setShowClosed(e.target.checked)} />
          Show fixed and ignored
        </label>
        <button onClick={() => load()} style={button}>Refresh</button>
      </div>

      <form
        onSubmit={e => { e.preventDefault(); add(); }}
        style={{ display: 'flex', gap: '8px', marginBottom: '14px', flexWrap: 'wrap' }}
      >
        <select value={chosen} onChange={e => setPicked(e.target.value)} aria-label="Project" style={field}>
          <option value="">Project</option>
          {keys.map(key => <option key={key} value={key}>{key}</option>)}
        </select>
        <select value={kind} onChange={e => setKind(e.target.value)} aria-label="Kind" style={field}>
          {KINDS.map(k => <option key={k} value={k}>{kindLabel(k)}</option>)}
        </select>
        <input
          value={text}
          onChange={e => setText(e.target.value)}
          placeholder="What got in the way?"
          aria-label="What got in the way?"
          style={{ ...field, flex: 1, minWidth: '200px' }}
        />
        <button type="submit" disabled={busy} style={{ ...button, cursor: busy ? 'wait' : 'pointer' }}>Log it</button>
      </form>

      {said && (
        <div role={said.ok ? 'status' : 'alert'} style={{ marginBottom: '12px', fontSize: '13px', color: said.ok ? 'var(--text-secondary)' : '#EF4444' }}>
          {said.text}
          {said.split && (
            <button disabled={busy} onClick={() => split(said.split as string)} style={{ ...button, marginLeft: '10px' }}>
              That was something else
            </button>
          )}
        </div>
      )}
      {loadFailed && (
        <div role="alert" style={{ marginBottom: '12px', padding: '10px 14px', borderRadius: '8px', border: '1px solid #EF444460', background: '#EF444415', color: '#EF4444', fontSize: '13px' }}>
          {log ? 'Could not load the friction log again, so this list may be out of date.' : 'Could not load the friction log.'}
        </div>
      )}

      {!log ? (!loadFailed &&<div style={muted}>Loading...</div>) : items.length === 0 ? (
        <div style={{ padding: '24px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px' }}>
          Nothing has kept getting in the way in the last {log.days} days.
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
          {shown.map(item => {
            const color = SEVERITY_COLORS[item.severity] || '#6B7280';
            const closed = item.status !== 'open';
            const expanded = open === item.ref;
            const hint = closeHint(item);
            return (
              <div key={item.ref} style={{
                background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px',
                padding: '12px 16px', opacity: closed ? 0.6 : 1, borderLeft: `3px solid ${color}`,
              }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: '14px' }}>
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <button
                      onClick={() => setOpen(expanded ? null : item.ref)}
                      aria-expanded={expanded}
                      style={{ background: 'none', border: 'none', padding: 0, margin: '0 0 4px', color: 'var(--text-primary)', fontSize: '14px', fontWeight: '500', cursor: 'pointer', textAlign: 'left', maxWidth: '100%', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', display: 'block', textDecoration: closed ? 'line-through' : 'none' }}
                    >{item.title}</button>
                    <div style={{ ...muted, display: 'flex', gap: '10px', flexWrap: 'wrap' }}>
                      <span style={{ color: 'var(--accent)', fontFamily: 'var(--mono)' }}>{frictionProject(item)}</span>
                      <span style={{ color }}>{item.severity}</span>
                      <span>{kindLabel(item.kind)}</span>
                      <span>{frictionCount(item)}</span>
                      {item.last_at && <span>{item.times === null ? '' : 'last '}{ago(item.last_at)}</span>}
                      {closed && <span>{item.status}</span>}
                      {item.came_back && <span style={{ color: SEVERITY_COLORS.high }}>back after it was fixed</span>}
                    </div>
                  </div>
                  <div style={{ display: 'flex', gap: '6px', flexShrink: 0, flexWrap: 'wrap', justifyContent: 'flex-end' }}>
                    {frictionActions(item).map(a => (
                      <button key={a.status} disabled={busy} onClick={() => mark(item, a.status)}
                        style={{ ...button, cursor: busy ? 'wait' : 'pointer' }}>{a.label}</button>
                    ))}
                  </div>
                </div>
                {expanded && (
                  <div style={{ marginTop: '12px', paddingTop: '12px', borderTop: '1px solid var(--border)', fontSize: '13px', color: 'var(--text-secondary)', overflowWrap: 'anywhere' }}>
                    <div style={{ marginBottom: '6px' }}>{item.title}</div>
                    {item.detail && <div style={{ marginBottom: '6px' }}>{item.detail}</div>}
                    {item.said.length > 0 && (
                      <ul style={{ margin: '0 0 6px', paddingLeft: '18px' }}>
                        {item.said.map((s, n) => <li key={n}>{s.text} <span style={muted}>({ago(s.at)})</span></li>)}
                      </ul>
                    )}
                    {hint && <div style={muted}>{hint}</div>}
                    <div style={muted}>In Telegram: {item.ref.slice(0, 6)}</div>
                  </div>
                )}
              </div>
            );
          })}
          {items.length > FIRST_SHOWN && (
            <button onClick={() => setShowAll(!showAll)} style={{ ...button, alignSelf: 'flex-start' }}>
              {showAll ? 'Show fewer' : `Show all ${items.length}`}
            </button>
          )}
          {log.more > 0 && <p style={{ ...muted, margin: 0 }}>{log.more} more are not shown.</p>}
        </div>
      )}
    </section>
  );
}
