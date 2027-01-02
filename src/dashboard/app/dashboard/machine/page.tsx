'use client';
import { type MouseEvent, type ReactNode, useCallback, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { ApiError, apiFetch } from '@/lib/api';
import {
  type AgentStatus,
  type Chart,
  type FanAdvice,
  type FanOverview,
  type GpuStatus,
  type MachineAlert,
  type MachineHistory,
  type MachineMode,
  type MachineModes,
  type MachineNow,
  type MachineRule,
  type MachineSeries,
  type MachineSource,
  type ModeFiled,
  type PowerAction,
  type PowerStatus,
  FAN_VERDICT,
  GROUP_LABELS,
  LEVEL_STYLE,
  LINE_COLORS,
  POWER_ACTIONS,
  RANGES,
  SOURCE_LABELS,
  actionFiledNote,
  ago,
  alertState,
  alertTitle,
  allNever,
  axisTicks,
  canCancel,
  chartLimits,
  chartsFor,
  axisRoom,
  shownReadings,
  unusedNote,
  describeSensor,
  detailOf,
  extrasNote,
  fanHeatLine,
  fanHeatOver,
  fanLightChoices,
  fanNeeds,
  fanResult,
  firstShown,
  fmtTick,
  fmtLimit,
  fmtReading,
  fmtValue,
  groupReadings,
  isWatch,
  historyQuery,
  hoverPoints,
  isStale,
  lasted,
  levelOf,
  modeFiledNote,
  modeNeeds,
  outageLine,
  powerEventTone,
  powerEventWords,
  powerFiledNote,
  ruleFor,
  ruleTitle,
  runsOf,
  saidAtTop,
  sortAlerts,
  stepLabel,
  summarize,
  timeLabel,
  timeSteps,
  timeTicks,
  untilLabel,
  upsLine,
  waitingWords,
  withOpen,
  yDomain,
} from '@/lib/machine';

// Readings come once a minute, so the page refreshes itself as often
const REFRESH_MS = 60_000;
// Recent alerts listed below the charts (the API keeps 180 days)
const ALERT_LIMIT = 50;
// How many rows of a long list show before Show all
const FEW_ALERTS = 10;
const FEW_POWER_EVENTS = 5;

// How long a page opened at one of its parts stays with it, and what ends that sooner
const STAY_MS = 5_000;
const MOVES = ['wheel', 'touchstart', 'pointerdown', 'keydown'];

// The page's parts, in its order, for the links at the top
const PARTS: [id: string, title: string][] = [
  ['now', 'Now'], ['mode', 'Mode'], ['fans-lights', 'Fans and lights'], ['fan-curves', 'Fan curves'], ['power', 'Power'],
  ['gpu', 'GPU broker'], ['history', 'History'], ['alerts', 'Alerts'], ['shut-down', 'Shut down'],
];

// A part says here what in it waits for Hunter, for the top of the page; null: nothing
type Tell = (part: string, line: string | null) => void;

type Data = {
  now: MachineNow;
  rules: MachineRule[];
  alerts: MachineAlert[] | null; // null: the recent alerts could not be loaded
  gpu: GpuStatus | null; // null: the broker could not be read; the rest of the page still shows
  charts: Chart[];
  history: Record<string, MachineHistory | null>; // by chart id; null: that chart failed to load; none: still loading
  hours: number;
  loadedAt: number;
};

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

// note: what the part is, in a line. more: how it works, for who wants to know
function Section({ id, title, note, more, children }: { id: string; title: string; note?: ReactNode; more?: ReactNode; children: ReactNode }) {
  return (
    <section id={id} className="page-part" style={{ marginBottom: '28px' }}>
      <h2 style={{ fontSize: '17px', fontWeight: '700', margin: '0 0 4px' }}>{title}</h2>
      {note && <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: 0 }}>{note}</p>}
      {more && (
        <details style={{ fontSize: '12px', color: 'var(--text-muted)', lineHeight: 1.5 }}>
          <summary style={{ cursor: 'pointer', padding: '2px 0' }}>How it works</summary>
          <div style={{ maxWidth: '720px', padding: '4px 0' }}>{more}</div>
        </details>
      )}
      <div style={{ marginTop: '12px' }}>{children}</div>
    </section>
  );
}

// A list's first rows, and a button for the rest
function FewRows<T>({ rows, few, children }: { rows: T[]; few: number; children: (shown: T[]) => ReactNode }) {
  const [all, setAll] = useState(false);
  return (
    <>
      {children(all ? rows : rows.slice(0, few))}
      {rows.length > few && (
        <button onClick={() => setAll(!all)} aria-expanded={all} style={{ ...smallButton, marginTop: '8px' }}>
          {all ? 'Show fewer' : `Show all ${rows.length}`}
        </button>
      )}
    </>
  );
}

function Empty({ children }: { children: ReactNode }) {
  return (
    <div style={{ padding: '24px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px' }}>
      {children}
    </div>
  );
}

const card = { background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '14px 16px' } as const;
// Every table below says its roles itself: on a phone its rows are blocks (.phone-rows in globals.css),
// and some browsers then no longer tell a screen reader that it is a table
const table = {
  width: '100%', borderCollapse: 'collapse', fontSize: '13px',
  background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px',
} as const;
const th = {
  textAlign: 'left', padding: '9px 12px', fontSize: '11px', fontWeight: '500', color: 'var(--text-muted)',
  textTransform: 'uppercase', letterSpacing: '0.04em', borderBottom: '1px solid var(--border)',
} as const;
const td = { padding: '9px 12px', borderBottom: '1px solid var(--border)', verticalAlign: 'top' } as const;
const num = { ...td, fontFamily: 'var(--mono)', textAlign: 'right', whiteSpace: 'nowrap' } as const;
const thNum = { ...th, textAlign: 'right' } as const;
const approvalsLink = <a href="/dashboard/approvals" style={{ color: 'var(--accent)' }}>Approvals page</a>;
const smallButton = {
  padding: '6px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'transparent', color: 'var(--text-secondary)', fontSize: '12px', cursor: 'pointer',
  flexShrink: 0,
} as const;

// The four machine modes. Asking files one approval request; Hunter approves it, then the
// Windows agent switches within a minute. Loaded on its own, so a failure here leaves the rest
function ModeSection({ loadedAt, tell }: { loadedAt: number; tell: Tell }) {
  const [state, setState] = useState<MachineModes | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [asking, setAsking] = useState<string | null>(null);
  // Set at once, before the next render: a double click files one request, not two
  const askingNow = useRef(false);

  // Only the newest load may set the section: an older one that answers late is dropped
  const latestLoad = useRef(0);
  const load = useCallback(() => {
    const id = ++latestLoad.current;
    return apiFetch('/api/machine/modes')
      .then((modes: MachineModes) => { if (id === latestLoad.current) { setState(modes); setError(null); } })
      .catch(e => { console.error(e); if (id === latestLoad.current) setError('The machine modes could not be loaded.'); });
  }, []);

  useEffect(() => { load(); }, [load, loadedAt]);

  async function ask(mode: MachineMode) {
    if (askingNow.current) return;
    askingNow.current = true;
    setAsking(mode.name);
    setNote(null);
    try {
      const filed: ModeFiled = await apiFetch('/api/machine/mode', { method: 'POST', body: JSON.stringify({ mode: mode.name }) });
      setNote(modeFiledNote(mode.label, filed));
    } catch (e) {
      setNote(e instanceof ApiError && e.detail ? e.detail : `Could not ask for ${mode.label}.`);
    } finally {
      askingNow.current = false;
      setAsking(null);
      load();
    }
  }

  // A request to approve goes to the Approvals page, a load that failed to this part
  const asked = state && modeNeeds(state);
  const approve = asked && saidAtTop(asked, error);
  const failed = asked ? null : error;
  useEffect(() => { tell('approvals', approve); tell('mode', failed); }, [tell, approve, failed]);

  return (
    <Section id="mode" title="Mode" note="Sets the PC's power plan, display, fans and lights in one go. Each switch waits for your OK." more={<>
      <p style={{ margin: '0 0 6px' }}>You give the OK on the {approvalsLink} or with /approve in Austin; /mode in Austin asks for a mode too. Morpheus, the Windows agent, then makes the switch within a minute. Modes don&apos;t switch on a schedule yet.</p>
      <p style={{ margin: '0 0 6px' }}>A mode&apos;s fans and lights run once a Fan Control config and an OpenRGB profile named after its key (normal, quiet_build, covert_sleep for Covert, high_performance) are in Morpheus&apos;s settings.</p>
      {state?.modes.map(mode => <div key={mode.name}>{mode.label}: <span style={{ fontFamily: 'var(--mono)', fontSize: '11px' }}>{mode.steps.map(stepLabel).join(' · ')}</span></div>)}
    </>}>
      {!state ? <Empty>{error ?? 'Loading...'}</Empty> : (
        <>
          {/* A later load that failed: the last state stays, marked as possibly old */}
          {error && <p role="alert" style={{ fontSize: '12px', color: 'var(--danger)', margin: '0 0 8px' }}>{error} This is what it showed last.</p>}
          <div style={{ fontSize: '13px', marginBottom: '10px', color: 'var(--text-secondary)' }}>
            {state.current
              ? <>Last switched to <b>{state.current.label}</b> ({state.current.key}{state.current.at ? `, ${ago(state.current.at, loadedAt)}` : ''})</>
              : 'No mode switched to yet.'}
            {state.waiting && <> · <b>{state.waiting.label}</b> {waitingWords(state.waiting.status)} ({state.waiting.key})</>}
          </div>
          {!state.agent_reachable && <p style={{ fontSize: '12px', color: 'var(--warning)', margin: '0 0 10px' }}>Morpheus can&apos;t be reached, so no mode can be switched to now. Fans and lights, below, says why.</p>}
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(min(220px, 100%), 1fr))', gap: '12px' }}>
            {state.modes.map(mode => {
              const current = state.current?.mode === mode.name; // what was switched to last
              return (
                <div key={mode.name} style={{ ...card, borderColor: current ? 'var(--accent)' : 'var(--border)' }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: '8px', marginBottom: '4px' }}>
                    <span style={{ flex: 1, fontSize: '13px', fontWeight: 600 }}>{mode.label}</span>
                    {/* While Morpheus isn't answering, a switch can't be filed (the API's 503) */}
                    <button onClick={() => ask(mode)} disabled={asking !== null || !state.agent_reachable}
                      title={state.agent_reachable ? undefined : 'Morpheus can\u2019t be reached'}
                      style={{ ...smallButton, cursor: asking ? 'wait' : state.agent_reachable ? 'pointer' : 'not-allowed' }}>
                      {asking === mode.name ? 'Asking...' : 'Switch'}
                    </button>
                  </div>
                  <div style={{ fontSize: '12px', color: 'var(--text-muted)', lineHeight: 1.5 }}>{mode.about}</div>
                  {/* While Morpheus isn't answering the line above says enough, once */}
                  {state.agent_reachable && extrasNote(mode) && (
                    <div style={{ fontSize: '11px', color: 'var(--text-muted)', marginTop: '4px' }}>{extrasNote(mode)}</div>
                  )}
                </div>
              );
            })}
          </div>
          {note && <p role="status" style={{ fontSize: '12px', color: 'var(--text-secondary)', margin: '10px 0 0' }}>{note}</p>}
        </>
      )}
    </Section>
  );
}

// Shut down and restart. Asking files one L3 request: nothing happens until Hunter approves it
// and confirms the code on the Approvals page or in Austin
function ShutdownSection() {
  const [note, setNote] = useState<string | null>(null);
  const [asking, setAsking] = useState<string | null>(null);
  // Set at once, before the next render: a double click files one request, not two
  const askingNow = useRef(false);

  async function ask(power: PowerAction) {
    if (askingNow.current) return;
    askingNow.current = true;
    setAsking(power.action);
    setNote(null);
    try {
      const filed: ModeFiled = await apiFetch('/api/machine/power', { method: 'POST', body: JSON.stringify({ action: power.action }) });
      setNote(powerFiledNote(power, filed));
    } catch (e) {
      setNote(e instanceof ApiError && e.detail ? e.detail : `Could not ask to ${power.what}.`);
    } finally {
      askingNow.current = false;
      setAsking(null);
    }
  }

  return (
    <Section id="shut-down" title="Shut down and restart" note="Each asks for your OK and then a confirm code. Windows gives notice, then closes every program."
      more={<>You give both on the {approvalsLink} or in Austin, where /shutdown and /reboot ask for the same. Morpheus, the Windows agent, then does it.</>}>
      <div style={{ display: 'flex', gap: '8px' }}>
        {POWER_ACTIONS.map(power => (
          <button key={power.action} onClick={() => ask(power)} disabled={asking !== null} style={{ ...smallButton, cursor: asking ? 'wait' : 'pointer' }}>
            {asking === power.action ? 'Asking...' : power.label}
          </button>
        ))}
      </div>
      {note && <p role="status" style={{ fontSize: '12px', color: 'var(--text-secondary)', margin: '10px 0 0' }}>{note}</p>}
    </Section>
  );
}

// The Fan Control configs and OpenRGB profiles Morpheus's settings list, each switchable on its
// own. Asking files one approval request (machine.control, L2) and runs within a minute of the OK
function FansLightsSection({ loadedAt }: { loadedAt: number }) {
  const [agent, setAgent] = useState<AgentStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [asking, setAsking] = useState<string | null>(null);
  const askingNow = useRef(false);
  const latestLoad = useRef(0);

  const load = useCallback(() => {
    const id = ++latestLoad.current;
    return apiFetch('/api/machine/agent')
      .then((state: AgentStatus) => { if (id === latestLoad.current) { setAgent(state); setError(null); } })
      .catch(e => { console.error(e); if (id === latestLoad.current) setError('Morpheus\u2019s state could not be loaded.'); });
  }, []);

  useEffect(() => { load(); }, [load, loadedAt]);

  async function ask(action: 'fan_config' | 'rgb_profile', value: string) {
    if (askingNow.current) return;
    askingNow.current = true;
    const id = `${action}:${value}`;
    const what = action === 'fan_config' ? `the ${value} fan config` : `the ${value} light profile`;
    setAsking(id);
    setNote(null);
    try {
      const filed: ModeFiled = await apiFetch('/api/machine/actions', { method: 'POST', body: JSON.stringify({ action, value }) });
      setNote(actionFiledNote(what, filed));
    } catch (e) {
      setNote(e instanceof ApiError && e.detail ? e.detail : `Could not ask for ${what}.`);
    } finally {
      askingNow.current = false;
      setAsking(null);
    }
  }

  const { fans, lights } = fanLightChoices(agent);
  const row = (title: string, action: 'fan_config' | 'rgb_profile', names: string[], empty: string) => (
    <div style={{ display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap', marginBottom: '8px' }}>
      <span style={{ fontSize: '12px', color: 'var(--text-muted)', width: '48px' }}>{title}</span>
      {names.length === 0
        ? <span style={{ fontSize: '12px', color: 'var(--text-muted)' }}>{empty}</span>
        : names.map(name => (
          <button key={name} onClick={() => ask(action, name)} disabled={asking !== null} style={{ ...smallButton, cursor: asking ? 'wait' : 'pointer' }}>
            {asking === `${action}:${name}` ? 'Asking...' : name.replace(/_/g, ' ')}
          </button>
        ))}
    </div>
  );

  return (
    <Section id="fans-lights" title="Fans and lights" note="The fans or the lights on their own. Each switch waits for your OK, like a mode."
      more="The buttons are the Fan Control configs and OpenRGB profiles that Morpheus's own settings list.">
      {/* A later load that failed: the last state stays, marked as possibly old */}
      {agent && error && <p role="alert" style={{ fontSize: '12px', color: 'var(--danger)', margin: '0 0 8px' }}>{error} This is what it showed last.</p>}
      {!agent ? <Empty>{error ?? 'Loading...'}</Empty>
        : !agent.configured ? <Empty>Morpheus isn&apos;t set up yet (APEX_MORPHEUS_KEY), so APEX can&apos;t switch fans or lights.</Empty>
        : !agent.reachable ? <Empty>Morpheus isn&apos;t answering, so its fan configs and light profiles can&apos;t be read{agent.error ? `: ${agent.error}` : '.'}</Empty>
        : (
          <>
            {row('Fans', 'fan_config', fans, 'No Fan Control configs in its settings yet (fan_control.configs).')}
            {row('Lights', 'rgb_profile', lights, 'No OpenRGB profiles in its settings yet (openrgb.profiles, after the device test).')}
            {note && <p role="status" style={{ fontSize: '12px', color: 'var(--text-secondary)', margin: '4px 0 0' }}>{note}</p>}
          </>
        )}
    </Section>
  );
}

// The fan curve check: each Fan Control profile's temperatures, the changes APEX suggests and what
// came of those already made. He makes them in Fan Control: nothing here changes a curve
function FanCurvesSection({ loadedAt, tell }: { loadedAt: number; tell: Tell }) {
  const [state, setState] = useState<FanOverview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [answering, setAnswering] = useState<string | null>(null);
  const answeringNow = useRef(false);
  const latestLoad = useRef(0);

  const load = useCallback(() => {
    const id = ++latestLoad.current;
    return apiFetch('/api/machine/fans')
      .then((fans: FanOverview) => { if (id === latestLoad.current) { setState(fans); setError(null); } })
      .catch(e => { console.error(e); if (id === latestLoad.current) setError('The fan curve check could not be loaded.'); });
  }, []);

  useEffect(() => { load(); }, [load, loadedAt]);

  async function answer(advice: FanAdvice, done: boolean) {
    if (answeringNow.current) return;
    answeringNow.current = true;
    setAnswering(advice.id);
    setNote(null);
    try {
      const fans: FanOverview = await apiFetch(`/api/machine/fans/${encodeURIComponent(advice.profile)}`, { method: 'POST', body: JSON.stringify({ done, advice_id: advice.id }) });
      latestLoad.current++;  // a load still on its way is older than this answer
      setState(fans);
      setError(null);
      setNote(done ? `Noted. ${advice.label} is checked again from now on.` : `Skipped. It isn\u2019t suggested again for ${advice.label} until its curves change.`);
    } catch (e) {
      setNote(e instanceof ApiError && e.detail ? e.detail : 'That could not be noted.');
      load();
    } finally {
      answeringNow.current = false;
      setAnswering(null);
    }
  }

  const open = state?.advice.filter(a => a.state === 'open') ?? [];
  const past = state?.advice.filter(a => a.state !== 'open') ?? [];
  const needs = saidAtTop(state && fanNeeds(state), error);
  useEffect(() => { tell('fan-curves', needs); }, [tell, needs]);
  return (
    <Section id="fan-curves" title="Fan curves" note="What to change in each Fan Control profile. You make the changes; APEX only suggests."
      more="Every 15 minutes APEX looks at how warm each profile lets the PC get in normal use, and works out the changes from that. /fans in Austin shows the same.">
      {/* A later load that failed: the last state stays, marked as possibly old */}
      {state && error && <p role="alert" style={{ fontSize: '12px', color: 'var(--danger)', margin: '0 0 8px' }}>{error} This is what it showed last.</p>}
      {!state ? <Empty>{error ?? 'Loading...'}</Empty>
        : !state.enabled ? <Empty>The fan curve check is off (FAN_CHECK).</Empty>
        : (
          <>
            {state.problem && <p style={{ fontSize: '12px', color: 'var(--warning)', margin: '0 0 8px' }}>{state.problem}</p>}
            {state.profiles.length === 0 ? !state.problem && <Empty>Nothing looked at yet. The first look comes within 15 minutes.</Empty> : (
              <>
                <div style={{ fontSize: '13px', marginBottom: '10px', color: 'var(--text-secondary)' }}>
                  {state.active
                    ? <>On now: <b>{state.active.label ?? 'a profile APEX does not know'}</b></>
                    : 'Which profile is on isn\u2019t known until you switch to a mode once.'}
                  {state.looked_at && ` · looked at ${ago(state.looked_at, loadedAt)}`}
                </div>
                {open.map(a => (
                  <div key={a.id} style={{ ...card, borderColor: 'var(--warning)', marginBottom: '12px' }}>
                    <div style={{ fontSize: '13px', fontWeight: 600, marginBottom: '4px' }}>{a.label}: change this in Fan Control</div>
                    {a.why.map(w => <div key={w} style={{ fontSize: '12px', color: 'var(--text-muted)', lineHeight: 1.5 }}>{w}</div>)}
                    <ol style={{ margin: '8px 0', paddingLeft: '20px', listStyle: 'decimal', fontSize: '13px', lineHeight: 1.6, overflowWrap: 'anywhere' }}>
                      {a.changes.map(c => <li key={c}>{c}</li>)}
                    </ol>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap' }}>
                      <button onClick={() => answer(a, true)} disabled={answering !== null} style={{ ...smallButton, cursor: answering ? 'wait' : 'pointer' }}>I made it</button>
                      <button onClick={() => answer(a, false)} disabled={answering !== null} style={{ ...smallButton, cursor: answering ? 'wait' : 'pointer' }}>Skip it</button>
                      <span style={{ fontSize: '11px', color: 'var(--text-muted)' }}>Once Fan Control saves it, it is seen without a press. Suggested {ago(a.at, loadedAt)}.</span>
                    </div>
                  </div>
                ))}
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(min(260px, 100%), 1fr))', gap: '12px' }}>
                  {state.profiles.map(p => {
                    const verdict = FAN_VERDICT[p.verdict] ?? FAN_VERDICT.watching;
                    return (
                      <div key={p.name} style={card}>
                        <div style={{ display: 'flex', alignItems: 'baseline', gap: '8px', marginBottom: '4px' }}>
                          <span style={{ flex: 1, fontSize: '13px', fontWeight: 600 }}>{p.label}</span>
                          <span style={{ fontSize: '12px', color: verdict.color }}>{verdict.label}</span>
                        </div>
                        {p.heat.map(h => (
                          <div key={h.part} style={{ fontSize: '12px', lineHeight: 1.6, color: fanHeatOver(h) ? 'var(--warning)' : 'var(--text-secondary)' }}>{fanHeatLine(h)}</div>
                        ))}
                        {p.verdict !== 'change' && p.verdict !== 'good' && <div style={{ fontSize: '12px', color: 'var(--text-muted)', marginTop: '4px', lineHeight: 1.5 }}>{p.summary}</div>}
                      </div>
                    );
                  })}
                </div>
              </>
            )}
            {past.length > 0 && (
              <div style={{ overflowX: 'auto', marginTop: '12px' }}>
                <table role="table" className="phone-rows" style={table}>
                  <thead role="rowgroup"><tr role="row"><th role="columnheader" style={th}>Profile</th><th role="columnheader" style={th}>Change</th><th role="columnheader" style={th}>What came of it</th></tr></thead>
                  <tbody role="rowgroup">
                    {past.map(a => (
                      <tr role="row" key={a.id}>
                        <td role="cell" style={{ ...td, whiteSpace: 'nowrap' }}>{a.label}</td>
                        <td role="cell" style={{ ...td, overflowWrap: 'anywhere' }}>{a.changes.map(c => <div key={c}>{c}</div>)}</td>
                        <td role="cell" data-label="What came of it" style={td}>
                          {a.state_words}{a.closed_at ? `, ${ago(a.closed_at, loadedAt)}` : ''}
                          {fanResult(a) && <div style={{ fontSize: '12px', color: 'var(--text-muted)' }}>{fanResult(a)}</div>}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            {note && <p role="status" style={{ fontSize: '12px', color: 'var(--text-secondary)', margin: '10px 0 0' }}>{note}</p>}
          </>
        )}
    </Section>
  );
}

const TONE_COLOR = { danger: 'var(--danger)', warning: 'var(--warning)', ok: 'var(--success)', muted: 'var(--text-muted)' } as const;

// The UPS and the power event log. Cancel stops the safe shutdown for this outage, as /ups
// cancel does. Loaded on its own, so a failure here leaves the rest of the page
function PowerSection({ loadedAt, tell }: { loadedAt: number; tell: Tell }) {
  const [state, setState] = useState<PowerStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  // A note belongs to the outage it was about: a later outage never shows it
  const [note, setNote] = useState<{ text: string; outage: string | null } | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const cancellingNow = useRef(false);
  const latestLoad = useRef(0);
  const load = useCallback(() => {
    const id = ++latestLoad.current;
    return apiFetch('/api/machine/power')
      .then((power: PowerStatus) => { if (id === latestLoad.current) { setState(power); setError(null); } })
      .catch(e => { console.error(e); if (id === latestLoad.current) setError('The UPS could not be loaded.'); });
  }, []);

  useEffect(() => { load(); }, [load, loadedAt]);

  async function cancel() {
    if (cancellingNow.current) return;
    cancellingNow.current = true;
    setCancelling(true);
    setNote(null);
    const outage = state?.now.outage_started_at ?? null;
    try {
      const power: PowerStatus = await apiFetch('/api/machine/power/cancel', { method: 'POST' });
      // A load that started before the cancel must not put the countdown back
      latestLoad.current++;
      setState(power);
      setError(null);
      setNote({ text: "Cancelled: APEX won't shut down for this outage, unless the battery gets low.", outage: power.now.outage_started_at });
    } catch (e) {
      setNote({ text: e instanceof ApiError && e.detail ? e.detail : 'Could not cancel the safe shutdown.', outage });
      load();
    } finally {
      cancellingNow.current = false;
      setCancelling(false);
    }
  }

  const outage = state && outageLine(state.now, loadedAt);
  const needs = saidAtTop(outage && state?.now.drill ? `Drill: ${outage}` : outage, error);
  useEffect(() => { tell('power', needs); }, [tell, needs]);

  return (
    <Section id="power" title="Power" note="The UPS, and every power loss. /ups in Austin shows the same."
      more="The UPS is read every 15 seconds. After a power loss Austin tells you, and once the cancel window ends APEX pauses, saves the documents, stops its containers and shuts Windows down.">
      {!state ? <Empty>{error ?? 'Loading...'}</Empty> : (
        <>
          {error && <p role="alert" style={{ fontSize: '12px', color: 'var(--danger)', margin: '0 0 8px' }}>{error} This is what it showed last.</p>}
          <div style={{ ...card, marginBottom: '12px', borderColor: state.now.outage_started_at ? 'var(--danger)' : 'var(--border)' }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap' }}>
              <span style={{ flex: '1 1 200px', fontSize: '13px', fontWeight: 600 }}>
                {upsLine(state)}{state.now.drill ? ' Drill running.' : ''}
              </span>
              {canCancel(state.now) && (
                <button onClick={cancel} disabled={cancelling} style={{ ...smallButton, cursor: cancelling ? 'wait' : 'pointer' }}>
                  {cancelling ? 'Cancelling...' : 'Cancel shutdown'}
                </button>
              )}
            </div>
            {outage && <div style={{ fontSize: '12px', color: 'var(--danger)', marginTop: '4px' }}>{outage}</div>}
            <div style={{ fontSize: '12px', color: 'var(--text-muted)', marginTop: '4px' }}>
              {state.settings.source === 'off' ? 'UPS_SOURCE in .env turns the watch on.'
                : state.settings.shutdown
                  ? `Automatic shutdown on: ${state.settings.cancel_minutes} minutes to cancel; at once below ${state.settings.critical_charge_pct}% or ${state.settings.critical_runtime_min} minutes of runtime.`
                  : 'Automatic shutdown off (UPS_SHUTDOWN=false): a power loss is logged and told, nothing else.'}
              {state.now.read_at && <> · read {ago(state.now.read_at, loadedAt)}</>}
            </div>
            {state.stopped_containers.length > 0 && (
              <div style={{ fontSize: '12px', color: 'var(--text-secondary)', marginTop: '4px' }}>
                Waiting to be started again: {state.stopped_containers.join(', ')}
              </div>
            )}
          </div>
          {note && note.outage === state.now.outage_started_at && <p role="status" style={{ fontSize: '12px', color: 'var(--text-secondary)', margin: '0 0 10px' }}>{note.text}</p>}
          {state.events.length === 0 ? <Empty>No power events yet.</Empty> : (
            <FewRows rows={state.events} few={FEW_POWER_EVENTS}>{shown => (
              <div style={{ overflowX: 'auto' }}>
                <table role="table" className="phone-rows" style={table}>
                  <thead role="rowgroup"><tr role="row"><th role="columnheader" style={th}>When</th><th role="columnheader" style={th}>Event</th><th role="columnheader" style={thNum}>Charge</th><th role="columnheader" style={thNum}>Runtime</th><th role="columnheader" style={th}>Detail</th></tr></thead>
                  <tbody role="rowgroup">
                    {shown.map(e => (
                      <tr role="row" key={e.id}>
                        <td role="cell" style={{ ...td, whiteSpace: 'nowrap', color: 'var(--text-secondary)' }}>
                          {new Date(e.at).toLocaleString('en-US', { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', second: '2-digit' })}
                        </td>
                        <td role="cell" style={{ ...td, whiteSpace: 'nowrap', color: TONE_COLOR[powerEventTone(e.kind)] }}>
                          {powerEventWords(e.kind)}{e.drill ? ' (drill)' : ''}
                        </td>
                        <td role="cell" data-label="Charge" style={num}>{e.charge_pct === null ? null : fmtValue(e.charge_pct, '%')}</td>
                        <td role="cell" data-label="Runtime" style={num}>{e.runtime_min === null ? null : `${Math.round(e.runtime_min)} min`}</td>
                        <td role="cell" style={{ ...td, color: 'var(--text-secondary)' }}>{e.detail}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}</FewRows>
          )}
        </>
      )}
    </Section>
  );
}

// Who sends the readings, in a line each: a source that has gone quiet says since when
function Sources({ sources, now }: { sources: MachineSource[]; now: number }) {
  return (
    <div style={{ display: 'flex', gap: '4px 18px', flexWrap: 'wrap', marginBottom: '12px', fontSize: '12px', color: 'var(--text-secondary)' }}>
      {sources.map(s => (
        <span key={s.source}>
          <span aria-hidden style={{ display: 'inline-block', width: '8px', height: '8px', borderRadius: '50%', marginRight: '6px', background: s.connected ? 'var(--success)' : 'var(--text-muted)' }} />
          {SOURCE_LABELS[s.source]?.name ?? s.source}{' '}
          <span style={{ color: s.connected ? 'var(--success)' : 'var(--text-muted)' }}>{s.connected ? 'sending' : 'not sending'}</span>
          <span style={{ color: 'var(--text-muted)' }}>, {s.last_seen ? `last ${ago(s.last_seen, now)}` : 'nothing yet'}</span>
        </span>
      ))}
    </div>
  );
}

function ReadingRow({ sensor, value, unit, rules, detail, takenAt, now }: {
  sensor: string; value: number; unit: string; rules: MachineRule[]; detail: string | null; takenAt: string; now: number;
}) {
  const rule = ruleFor(sensor, rules);
  const level = levelOf(value, rule);
  const style = LEVEL_STYLE[level];
  const pct = unit === '%' ? Math.max(0, Math.min(100, value)) : null;
  // A sensor that has stopped while the rest of its card keeps sending says how old its reading is
  const stale = isStale(takenAt, now);
  return (
    <div style={{ padding: '6px 0', opacity: stale ? 0.6 : 1 }} title={sensor}>
      <div style={{ display: 'flex', alignItems: 'baseline', gap: '8px', fontSize: '13px' }}>
        <span style={{ flex: 1, color: 'var(--text-secondary)' }}>
          {describeSensor(sensor).label}
          {stale && <span style={{ fontSize: '11px', color: 'var(--text-muted)' }}> · {ago(takenAt, now)}</span>}
        </span>
        {level !== 'ok' && (
          <span style={{ fontSize: '11px', color: style.color }}>{style.icon} {style.label}</span>
        )}
        <span style={{ fontFamily: 'var(--mono)', fontWeight: 600 }}>{fmtReading(sensor, value, unit)}</span>
      </div>
      {detail && <div style={{ fontSize: '11px', color: 'var(--text-muted)', textAlign: 'right', fontFamily: 'var(--mono)' }}>{detail}</div>}
      {pct !== null && (
        <div aria-hidden style={{ height: '4px', borderRadius: '2px', background: 'var(--bg-elevated)', marginTop: '4px', overflow: 'hidden' }}>
          <div style={{ width: `${pct}%`, height: '100%', borderRadius: '2px', background: level === 'ok' ? 'var(--accent)' : style.color }} />
        </div>
      )}
    </div>
  );
}

// ── The history chart ────────────────────────────────────────────

const H = 200;
const M = { left: 48, right: 14, top: 12, bottom: 26 };

function LineChart({ chart, history, rules, loadedAt }: { chart: Chart; history: MachineHistory; rules: MachineRule[]; loadedAt: number }) {
  // The moment under the pointer, kept with the load it was measured on: a refresh or a new range
  // moves the time scale, so an old moment is dropped until the pointer moves again
  const [hoverAt, setHoverAt] = useState<{ t: number; of: MachineHistory } | null>(null);
  const hoverT = hoverAt && hoverAt.of === history ? hoverAt.t : null;
  const setHoverT = (t: number | null) => setHoverAt(t === null ? null : { t, of: history });
  const svgRef = useRef<SVGSVGElement>(null);
  const series: MachineSeries[] = chart.sensors.map(s =>
    history.series.find(x => x.sensor === s) ?? { sensor: s, unit: chart.unit, points: [] });
  const hasPoints = series.some(s => s.points.length > 0);
  // Drawn as wide as it is shown, so its labels keep their size on a phone
  const [W, setW] = useState(480);
  const boxRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!hasPoints || !boxRef.current) return;
    const seen = new ResizeObserver(([entry]) => setW(Math.max(200, Math.round(entry.contentRect.width))));
    seen.observe(boxRef.current);
    return () => seen.disconnect();
  }, [hasPoints]);
  const limits = chartLimits(chart.sensors, rules);
  const [y0, y1] = yDomain(series, chart.unit, limits.map(l => l.over));
  const end = loadedAt;
  const start = end - history.hours * 3_600_000;
  const x = (t: number) => left + ((t - start) / (end - start)) * (W - left - M.right);
  const y = (v: number) => H - M.bottom - ((v - y0) / (y1 - y0 || 1)) * (H - M.top - M.bottom);
  const { values: yTicks, step: yStep } = axisTicks(y0, y1);
  const ticks = timeTicks(start, end, timeSteps(W));

  // Wide enough for the longest label: "2400 rpm" lost its first figure in a fixed margin
  const left = axisRoom(yTicks.map(v => fmtTick(v, yStep, chart.unit)), M.left);

  const onMove = (e: MouseEvent<SVGSVGElement>) => {
    const rect = svgRef.current?.getBoundingClientRect();
    if (!rect || !rect.width) return;
    const vx = ((e.clientX - rect.left) / rect.width) * W;
    if (vx < left || vx > W - M.right) { setHoverT(null); return; }
    setHoverT(start + ((vx - left) / (W - left - M.right)) * (end - start));
  };

  // Every mark and the tooltip's time are one bucket; a line with no point in it is left out
  const hover = hoverT === null ? null : hoverPoints(series, hoverT, 2.5 * history.step_seconds * 1000);
  const hovered = hover ? hover.hits.map(({ index, point }) => ({ s: series[index], i: index, p: point })) : [];
  const hoverX = hover && hovered.length ? x(hover.start) : null;

  return (
    <div style={{ ...card, position: 'relative' }}>
      <div style={{ display: 'flex', alignItems: 'baseline', gap: '10px', marginBottom: '6px', flexWrap: 'wrap' }}>
        <h3 style={{ fontSize: '13px', fontWeight: 600, margin: 0 }}>{chart.title}</h3>
        {series.length === 1 && <span style={{ fontSize: '12px', color: 'var(--text-muted)' }}>{describeSensor(series[0].sensor).label}</span>}
      </div>
      {series.length > 1 && (
        <div style={{ display: 'flex', gap: '14px', flexWrap: 'wrap', marginBottom: '6px', fontSize: '12px', color: 'var(--text-secondary)' }}>
          {series.map((s, i) => (
            <span key={s.sensor} style={{ display: 'inline-flex', alignItems: 'center', gap: '6px' }}>
              <span aria-hidden style={{ width: '12px', height: '2px', borderRadius: '1px', background: LINE_COLORS[i] }} />
              {describeSensor(s.sensor).label}
            </span>
          ))}
        </div>
      )}
      {!hasPoints ? <Empty>No readings in this range yet.</Empty> : (
        <div ref={boxRef}><svg ref={svgRef} viewBox={`0 0 ${W} ${H}`} style={{ width: '100%', height: 'auto', display: 'block' }}
          role="img" aria-label={`${chart.title} over the last ${history.hours} hours`}
          onMouseMove={onMove} onMouseLeave={() => setHoverT(null)}>
          {yTicks.map(v => (
            <g key={v}>
              <line x1={left} x2={W - M.right} y1={y(v)} y2={y(v)} stroke="var(--border)" strokeWidth={1} />
              <text x={left - 6} y={y(v) + 4} textAnchor="end" fontSize={10} fill="var(--text-muted)" fontFamily="var(--mono)">
                {fmtTick(v, yStep, chart.unit)}
              </text>
            </g>
          ))}
          {ticks.map((t, i) => (
            <text key={t} x={x(t)} y={H - 8} fontSize={10} fill="var(--text-muted)"
              textAnchor={i === 0 ? 'start' : i === ticks.length - 1 ? 'end' : 'middle'}>
              {timeLabel(t, history.hours)}
            </text>
          ))}
          {limits.map(l => (
            <g key={l.over}>
              <line x1={left} x2={W - M.right} y1={y(l.over)} y2={y(l.over)} stroke="var(--danger)" strokeOpacity={0.6} strokeWidth={1} strokeDasharray="4 4" />
              <text x={W - M.right} y={y(l.over) - 4 < M.top + 8 ? y(l.over) + 12 : y(l.over) - 4} textAnchor="end" fontSize={10} fill="var(--text-muted)">{l.label}</text>
            </g>
          ))}
          {series.map((s, i) => runsOf(s.points, history.step_seconds).map((run, j) => {
            const line = run.map((p, k) => `${k ? 'L' : 'M'}${x(Date.parse(p.start)).toFixed(1)},${y(p.avg).toFixed(1)}`).join('');
            const band = series.length === 1 && run.length > 1
              ? run.map((p, k) => `${k ? 'L' : 'M'}${x(Date.parse(p.start)).toFixed(1)},${y(p.max).toFixed(1)}`).join('')
                + [...run].reverse().map(p => `L${x(Date.parse(p.start)).toFixed(1)},${y(p.min).toFixed(1)}`).join('') + 'Z'
              : null;
            return (
              <g key={`${s.sensor}-${j}`}>
                {band && <path d={band} fill={LINE_COLORS[i]} fillOpacity={0.15} stroke="none" />}
                {run.length === 1
                  ? <circle cx={x(Date.parse(run[0].start))} cy={y(run[0].avg)} r={2} fill={LINE_COLORS[i]} />
                  : <path d={line} fill="none" stroke={LINE_COLORS[i]} strokeWidth={2} strokeLinejoin="round" strokeLinecap="round" />}
              </g>
            );
          }))}
          {hoverX !== null && (
            <g pointerEvents="none">
              <line x1={hoverX} x2={hoverX} y1={M.top} y2={H - M.bottom} stroke="var(--text-muted)" strokeWidth={1} />
              {hovered.map(h => (
                <circle key={h.s.sensor} cx={hoverX} cy={y(h.p!.avg)} r={4} fill={LINE_COLORS[h.i]} stroke="var(--bg-surface)" strokeWidth={2} />
              ))}
            </g>
          )}
        </svg></div>
      )}
      {hoverX !== null && hovered.length > 0 && (
        <div role="status" className="chart-readings" style={{
          // Beside the line, and never outside the card
          left: `clamp(8px, ${(hoverX / W) * 100}% ${hoverX > W / 2 ? '- 252px' : '+ 18px'}, 100% - 248px)`,
          background: 'var(--bg-elevated)', border: '1px solid var(--border-bright)', borderRadius: '8px',
          padding: '8px 10px', fontSize: '12px', pointerEvents: 'none', boxShadow: '0 4px 12px #0006',
        }}>
          <div style={{ color: 'var(--text-muted)', marginBottom: '4px' }}>
            {new Date(Date.parse(hovered[0].p!.start)).toLocaleString('en-US', { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })}
          </div>
          {hovered.map(h => (
            <div key={h.s.sensor} style={{ display: 'flex', alignItems: 'center', gap: '6px', marginTop: '2px' }}>
              <span aria-hidden style={{ width: '8px', height: '8px', borderRadius: '50%', background: LINE_COLORS[h.i], flexShrink: 0 }} />
              <span style={{ flex: 1, color: 'var(--text-secondary)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{describeSensor(h.s.sensor).label}</span>
              <span style={{ fontFamily: 'var(--mono)', color: 'var(--text-primary)' }}>{fmtValue(h.p!.avg, chart.unit)}</span>
              {h.p!.max !== h.p!.min && (
                <span style={{ fontFamily: 'var(--mono)', color: 'var(--text-muted)', fontSize: '11px' }}>
                  {fmtValue(h.p!.min, chart.unit)}–{fmtValue(h.p!.max, chart.unit)}
                </span>
              )}
            </div>
          ))}
        </div>
      )}
      {hasPoints && (
        <details style={{ marginTop: '6px' }}>
          <summary style={{ fontSize: '11px', color: 'var(--text-muted)', cursor: 'pointer' }}>As a table</summary>
          <div style={{ overflowX: 'auto' }}>
            <table role="table" className="phone-rows" style={{ ...table, marginTop: '6px', fontSize: '12px' }}>
              <thead role="rowgroup"><tr role="row"><th role="columnheader" style={th}>Sensor</th><th role="columnheader" style={thNum}>Lowest</th><th role="columnheader" style={thNum}>Average</th><th role="columnheader" style={thNum}>Highest</th></tr></thead>
              <tbody role="rowgroup">
                {series.map(s => {
                  const sum = summarize(s.points);
                  return (
                    <tr role="row" key={s.sensor}>
                      <td role="cell" style={td}>{describeSensor(s.sensor).label}</td>
                      <td role="cell" data-label="Lowest" style={num}>{fmtValue(sum?.min, chart.unit)}</td>
                      <td role="cell" data-label="Average" style={num}>{fmtValue(sum?.avg, chart.unit)}</td>
                      <td role="cell" data-label="Highest" style={num}>{fmtValue(sum?.max, chart.unit)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </details>
      )}
    </div>
  );
}

// ── The page ─────────────────────────────────────────────────────

// Each request gives up after this, so a stalled one ends the load (and the timer's next tick
// can start another) instead of holding it open
const REQUEST_TIMEOUT_MS = 45_000;
const timed = (): RequestInit => ({ signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS) });

// A part of the page that may fail on its own: null, and logged, instead of failing the load
function optional<T>(request: Promise<T>): Promise<T | null> {
  return request.catch(e => {
    console.error(e);
    return null;
  });
}

async function loadHistory(chart: Chart, hours: number): Promise<MachineHistory | null> {
  try {
    return await apiFetch(`/api/machine/history${historyQuery(chart.sensors, hours)}`, timed());
  } catch (e) {
    console.error(e);
    return null;
  }
}

export default function MachinePage() {
  const [data, setData] = useState<Data | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [hours, setHours] = useState(24);
  // A range that failed to load, until another range is picked
  const [rangeError, setRangeError] = useState<string | null>(null);
  // What waits for him, by the part of the page it is in
  const [needs, setNeeds] = useState<Record<string, string | null>>({});
  const tell = useCallback<Tell>((part, line) => setNeeds(prev => ((prev[part] ?? null) === line ? prev : { ...prev, [part]: line })), []);
  // Each load takes a number; only the newest one's answer is used, so a slow older answer
  // (from the timer, Refresh or a new range) never overwrites a newer one
  const latestLoad = useRef(0);
  // The range the charts show now. A new range that fails to load sets the chips back to it, so
  // the pressed chip never names a span the charts are not showing
  const shownHours = useRef<number | null>(null);
  // The load still running, if any. The minute timer skips a tick while one runs, so a slow load
  // is never cut short by the next tick; Refresh and a new range still replace it
  const inFlight = useRef<number | null>(null);

  const load = useCallback((span: number): Promise<void> => {
    const id = ++latestLoad.current;
    inFlight.current = id;
    return Promise.all([
      apiFetch('/api/machine/now', timed()) as Promise<MachineNow>,
      // Only the readings are needed for the page: the rest failing leaves its own part empty
      optional(apiFetch('/api/machine/rules', timed()) as Promise<MachineRule[]>),
      optional(apiFetch(`/api/machine/alerts?limit=${ALERT_LIMIT}`, timed()) as Promise<MachineAlert[]>),
      optional(apiFetch('/api/gpu', timed()) as Promise<GpuStatus>),
    ])
      .then(async ([now, rules, alerts, gpu]) => {
        const charts = chartsFor(shownReadings(now).map(r => r.sensor));
        if (id !== latestLoad.current) return;
        const loadedAt = Date.now();
        // The first time, all but the charts shows at once: a power outage and its Cancel don't wait
        setData(prev => prev ?? { now, charts, hours: span, loadedAt, rules: rules ?? [], alerts, gpu, history: {} });
        if (shownHours.current === null) setLoadError(null);
        const loaded = await Promise.all(charts.map(c => loadHistory(c, span)));
        if (id !== latestLoad.current) return;
        // A new range none of whose charts loaded is a failed range change: keep the charts shown
        if (shownHours.current !== null && span !== shownHours.current && charts.length && loaded.every(h => h === null)) {
          throw new Error(`no chart loaded for ${span} hours`);
        }
        shownHours.current = span;
        // A part that fails to refresh keeps what it showed: the rules (so limits and marks stay),
        // the alerts, the GPU broker, and a chart when it was the same range (also the reload that
        // follows a failed range change). A failed request never blanks what was on screen
        setData(prev => ({
          now, charts, hours: span, loadedAt,
          rules: rules ?? prev?.rules ?? [],
          alerts: alerts ?? prev?.alerts ?? null,
          gpu: gpu ?? prev?.gpu ?? null,
          history: Object.fromEntries(charts.map((c, i) => [
            c.id, loaded[i] ?? (prev && prev.hours === span ? prev.history[c.id] ?? null : null)])),
        }));
        const missing = [
          loaded.some(h => h === null) && 'some charts',
          rules === null && 'the alert rules',
          alerts === null && 'the recent alerts',
        ].filter(Boolean);
        setLoadError(missing.length ? `Could not load ${missing.join(', ')}.` : null);
      })
      .catch(e => {
        if (id !== latestLoad.current) return;
        console.error(e);
        const shown = shownHours.current;
        if (shown !== null && shown !== span) {
          // Kept apart from loadError: the reload of the range shown, which follows, clears that one
          setRangeError(`Could not load ${RANGES.find(r => r.hours === span)?.label ?? `${span} hours`}; the charts still show ${RANGES.find(r => r.hours === shown)?.label ?? `${shown} hours`}.`);
          setHours(shown);
        } else {
          setLoadError('Could not load the machine readings.');
        }
      })
      .finally(() => {
        if (inFlight.current === id) inFlight.current = null;
      });
  }, []);

  useEffect(() => {
    load(hours);
    const timer = setInterval(() => {
      if (document.visibilityState === 'visible' && inFlight.current === null) load(hours);
    }, REFRESH_MS);
    return () => clearInterval(timer);
  }, [hours, load]);

  // Goes to a part and stays with it while the parts over it still load and grow: until he moves
  // himself, or for a few seconds
  const staying = useRef<(() => void) | null>(null);
  const stayWith = useCallback((id: string) => {
    staying.current?.();
    const part = document.getElementById(id);
    if (!part?.parentElement) return;
    const grown = new ResizeObserver(() => part.scrollIntoView());
    const stop = () => {
      grown.disconnect();
      clearTimeout(timer);
      MOVES.forEach(move => window.removeEventListener(move, stop));
      staying.current = null;
    };
    const timer = setTimeout(stop, STAY_MS);
    MOVES.forEach(move => window.addEventListener(move, stop, { passive: true }));
    grown.observe(part.parentElement); // tells the size it has now, too
    staying.current = stop;
  }, []);
  useEffect(() => () => staying.current?.(), []);
  // An address that names a part, opened or loaded again: the part is there only now
  const ready = data !== null;
  useEffect(() => {
    if (ready && window.location.hash) stayWith(window.location.hash.slice(1));
  }, [ready, stayWith]);

  const header = (
    <div style={{ marginBottom: '20px', display: 'flex', alignItems: 'flex-start', gap: '12px' }}>
      <div style={{ flex: 1 }}>
        <h1 style={{ fontSize: '22px', fontWeight: '700', margin: '0 0 4px' }}>Machine</h1>
        <p style={{ fontSize: '13px', color: 'var(--text-muted)', margin: 0 }}>
          The build node&apos;s GPU, CPU, memory, disks and temperatures, with their history and alerts
        </p>
      </div>
      <button onClick={() => { if (!data) setLoadError(null); load(hours); }} style={smallButton}>Refresh</button>
    </div>
  );
  const errorBox = loadError && (
    <div role="alert" style={{ marginBottom: '16px', padding: '10px 14px', borderRadius: '8px', border: '1px solid #EF444460', background: '#EF444415', color: '#EF4444', fontSize: '13px' }}>
      {loadError}
    </div>
  );

  // A failed first load shows only the error, never an empty page that looks like no readings
  if (!data) {
    return (
      <div>
        {header}
        {errorBox}
        <p style={{ fontSize: '13px', color: 'var(--text-muted)', margin: 0 }}>
          {loadError ? 'The page tries again every minute, or press Refresh.' : 'Loading the newest readings...'}
        </p>
      </div>
    );
  }

  const { now, rules, gpu, charts, history, loadedAt } = data;
  const groups = groupReadings(shownReadings(now));
  const windows = now.sources.find(s => s.source === 'windows');
  const waiting: [line: string | null | undefined, href: string, where: string][] = [
    [needs.power, '#power', 'Power'],
    [needs.approvals, '/dashboard/approvals', 'Approvals page'],
    [needs.mode, '#mode', 'Mode'],
    [needs['fan-curves'], '#fan-curves', 'Fan curves'],
  ];
  const openAlerts = sortAlerts(now.alerts);
  const alerts = data.alerts && sortAlerts(withOpen(data.alerts, now.alerts));

  return (
    <div>
      {header}
      {errorBox}

      {openAlerts.length > 0 && (
        <div role="alert" style={{ marginBottom: '20px', padding: '12px 14px', borderRadius: '10px', border: '1px solid #EF444460', background: '#EF444415' }}>
          <div style={{ fontSize: '13px', fontWeight: 600, color: 'var(--danger)', marginBottom: '6px' }}>
            ▲ {openAlerts.length === 1 ? '1 alert is open' : `${openAlerts.length} alerts are open`}
          </div>
          {openAlerts.map(a => (
            <div key={a.id} style={{ fontSize: '13px', color: 'var(--text-primary)', marginTop: '2px' }}>
              {/* An open alert can be back under its limit and still waiting to clear, so it says
                  how long it has been open, not how long it has been over */}
              {alertTitle(a, rules)}: now <b style={{ fontFamily: 'var(--mono)' }}>{fmtReading(a.sensor, a.value, describeUnit(a.sensor, rules, now))}</b>,
              {!isWatch(a.sensor) && ` limit ${fmtLimit(a.sensor, a.threshold, describeUnit(a.sensor, rules, now))},`} open for {lasted(a.started_at, null, loadedAt)}
            </div>
          ))}
        </div>
      )}

      {waiting.some(([line]) => line) && (
        <div role="status" style={{ marginBottom: '20px', padding: '12px 14px', borderRadius: '10px', border: '1px solid #F59E0B60', background: '#F59E0B15', fontSize: '13px' }}>
          {waiting.map(([line, href, where]) => line && (
            <div key={where} style={{ padding: '2px 0' }}>{line} <Link href={href} onClick={() => { if (href.startsWith('#')) stayWith(href.slice(1)); }} style={{ color: 'var(--accent)', whiteSpace: 'nowrap' }}>{where}</Link></div>
          ))}
        </div>
      )}

      <nav aria-label="On this page" style={{ display: 'flex', gap: '0 16px', flexWrap: 'wrap', marginBottom: '20px', fontSize: '13px' }}>
        {PARTS.map(([id, title]) => <Link key={id} href={`#${id}`} onClick={() => stayWith(id)} style={{ color: 'var(--accent)', padding: '6px 0' }}>{title}</Link>)}
      </nav>

      <Section id="now" title="Now" note="The newest reading of each sensor. Austin sends an alert when one stays over its limit."
        more={<>The readings come in once a minute. {now.sources.map(s => SOURCE_LABELS[s.source]).filter(Boolean).map(s => `${s.name}: ${s.what}.`).join(' ')}</>}>
        <Sources sources={now.sources} now={loadedAt} />
        {groups.length === 0 ? <Empty>No readings in the last day. The readings job runs every minute in apex-api.</Empty> : (
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(min(260px, 100%), 1fr))', gap: '12px' }}>
            {groups.map(g => (
              <div key={g.group} style={card}>
                <div style={{ fontSize: '11px', color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.05em', marginBottom: '4px' }}>{GROUP_LABELS[g.group]}</div>
                {allNever(g.readings, loadedAt) ? (
                  <details style={{ fontSize: '13px', color: 'var(--text-secondary)' }}>
                    <summary style={{ cursor: 'pointer', padding: '6px 0' }}>All set to Never</summary>
                    {g.readings.map(r => <ReadingRow key={r.sensor} sensor={r.sensor} value={r.value} unit={r.unit} rules={rules} detail={null} takenAt={r.taken_at} now={loadedAt} />)}
                  </details>
                ) : g.readings.map(r => <ReadingRow key={r.sensor} sensor={r.sensor} value={r.value} unit={r.unit} rules={rules} detail={detailOf(r.sensor, now.sensors)} takenAt={r.taken_at} now={loadedAt} />)}
                <div style={{ fontSize: '11px', color: 'var(--text-muted)', marginTop: '4px' }}>
                  {ago(g.readings.reduce((a, r) => (r.taken_at > a ? r.taken_at : a), g.readings[0].taken_at), loadedAt)}
                </div>
              </div>
            ))}
            {windows && !windows.connected && (
              <div style={{ ...card, borderStyle: 'dashed' }}>
                <div style={{ fontSize: '11px', color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.05em', marginBottom: '4px' }}>From Windows</div>
                <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: 0, lineHeight: 1.5 }}>
                  CPU, motherboard, drive and GPU hot spot temperatures, fan speeds and Windows&apos; own CPU and memory use show here once Morpheus, the Windows agent, sends them.
                </p>
              </div>
            )}
          </div>
        )}
        {unusedNote(now) && <p style={{ fontSize: '11px', color: 'var(--text-muted)', margin: '8px 0 0', lineHeight: 1.5 }}>{unusedNote(now)}</p>}
      </Section>

      <ModeSection loadedAt={loadedAt} tell={tell} />
      <FansLightsSection loadedAt={loadedAt} />
      <FanCurvesSection loadedAt={loadedAt} tell={tell} />
      <PowerSection loadedAt={loadedAt} tell={tell} />

      <Section id="gpu" title="GPU broker" note="Local model calls wait in one queue, so the GPU never runs out of memory. /gpu in Austin sets holds.">
        {!gpu ? <Empty>The GPU broker could not be read. The page tries again every minute.</Empty> : (
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(min(260px, 100%), 1fr))', gap: '12px' }}>
            <div style={card}>
              <div style={{ fontSize: '13px', fontWeight: 600, marginBottom: '6px' }}>
                {gpu.enabled ? `On, ${gpu.slots} ${gpu.slots === 1 ? 'job' : 'jobs'} at once` : 'Off (GPU_BROKER is not set)'}
              </div>
              <div style={{ fontSize: '12px', color: 'var(--text-secondary)' }}>
                {gpu.hold
                  ? <>Held for <b>{gpu.hold.level === 'gaming' ? 'gaming' : 'PC in use'}</b> ({gpu.hold.source}) until {untilLabel(gpu.hold.until, loadedAt)}{gpu.hold.reason ? `: ${gpu.hold.reason}` : ''}</>
                  : 'No hold: GPU work runs as it comes.'}
              </div>
              {/* The hold above is the one that counts; any other source's hold is listed too */}
              {gpu.holds.filter(h => h.source !== gpu.hold?.source).map(h => (
                <div key={h.source} style={{ fontSize: '12px', color: 'var(--text-muted)', marginTop: '2px' }}>
                  Also held for {h.level === 'gaming' ? 'gaming' : 'PC in use'} ({h.source}) until {untilLabel(h.until, loadedAt)}{h.reason ? `: ${h.reason}` : ''}
                </div>
              ))}
              {gpu.memory && (
                <div style={{ fontSize: '12px', color: 'var(--text-muted)', marginTop: '6px' }}>
                  VRAM free {fmtValue(gpu.memory.free_gb, 'GB')} of {fmtValue(gpu.memory.total_gb, 'GB')}, read {ago(gpu.memory.read_at, loadedAt)}
                  {Object.keys(gpu.memory.loaded).length > 0 && <> · loaded: {Object.entries(gpu.memory.loaded).map(([m, gb]) => `${m} (${fmtValue(gb, 'GB')})`).join(', ')}</>}
                </div>
              )}
            </div>
            <div style={card}>
              <div style={{ fontSize: '11px', color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.05em', marginBottom: '4px' }}>Running</div>
              {gpu.running.length === 0 ? <div style={{ fontSize: '12px', color: 'var(--text-muted)' }}>Nothing</div>
                : gpu.running.map((j, i) => <div key={i} style={{ fontSize: '12px' }}>{j.name} <span style={{ color: 'var(--text-muted)' }}>{j.model} · {j.kind} · {j.seconds}s</span></div>)}
              <div style={{ fontSize: '11px', color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.05em', margin: '10px 0 4px' }}>Waiting</div>
              {gpu.waiting.length === 0 ? <div style={{ fontSize: '12px', color: 'var(--text-muted)' }}>Nothing</div>
                : gpu.waiting.map((j, i) => <div key={i} style={{ fontSize: '12px' }}>{j.name} <span style={{ color: 'var(--text-muted)' }}>{j.model} · {j.seconds}s{j.waiting_for ? ` · for ${j.waiting_for}` : ''}</span></div>)}
            </div>
          </div>
        )}
      </Section>

      <Section id="history" title="History" note={data.hours > 24 * 7
        ? 'Each point is an average of hourly figures. The table under a chart has the lowest and highest.'
        : 'Each point is an average of the readings in it. A gap means no readings then.'}>
        <div style={{ display: 'flex', gap: '8px', marginBottom: '14px', flexWrap: 'wrap', alignItems: 'center' }}>
          {RANGES.map(r => <Chip key={r.hours} label={r.label} active={hours === r.hours} onClick={() => { setRangeError(null); setHours(r.hours); }} />)}
          {hours !== data.hours && <span style={{ fontSize: '12px', color: 'var(--text-muted)' }}>Loading...</span>}
          {rangeError && <span role="alert" style={{ fontSize: '12px', color: 'var(--danger)' }}>{rangeError}</span>}
        </div>
        {charts.length === 0 ? <Empty>Charts show once there are readings.</Empty> : (
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(min(420px, 100%), 1fr))', gap: '12px' }}>
            {charts.map(c => history[c.id]
              ? <LineChart key={c.id} chart={c} history={history[c.id]!} rules={rules} loadedAt={loadedAt} />
              : <div key={c.id} style={card}><h3 style={{ fontSize: '13px', fontWeight: 600, margin: '0 0 6px' }}>{c.title}</h3><Empty>{/* After an error nothing is on its way any more, until the next load */}{history[c.id] === undefined && !loadError ? 'Loading...' : 'This chart could not be loaded.'}</Empty></div>)}
          </div>
        )}
      </Section>

      <Section id="alerts" title="Recent alerts" note={`The last ${ALERT_LIMIT}, open ones first. Alerts only tell: nothing on the machine is changed.`}>
        {!alerts ? <Empty>The recent alerts could not be loaded. The page tries again every minute.</Empty> : alerts.length === 0 ? <Empty>No alerts yet.</Empty> : (
          <FewRows rows={alerts} few={firstShown(alerts, FEW_ALERTS)}>{shown => (
            <div style={{ overflowX: 'auto' }}>
              <table role="table" className="phone-rows" style={table}>
                <thead role="rowgroup">
                  <tr role="row">
                    <th role="columnheader" style={th}>Alert</th>
                    <th role="columnheader" style={thNum}>Peak</th>
                    <th role="columnheader" style={thNum}>Limit</th>
                    <th role="columnheader" style={th}>Started</th>
                    <th role="columnheader" style={th}>Lasted</th>
                    <th role="columnheader" style={th}>State</th>
                  </tr>
                </thead>
                <tbody role="rowgroup">
                  {shown.map(a => {
                    const unit = describeUnit(a.sensor, rules, now);
                    return (
                      <tr role="row" key={a.id}>
                        <td role="cell" style={td}>
                          {alertTitle(a, rules)}
                          <div style={{ fontSize: '11px', color: 'var(--text-muted)', fontFamily: 'var(--mono)' }}>{a.sensor}</div>
                        </td>
                        <td role="cell" data-label="Peak" style={num}>{fmtReading(a.sensor, a.peak, unit)}</td>
                        <td role="cell" data-label="Limit" style={{ ...num, color: 'var(--text-muted)' }}>{fmtLimit(a.sensor, a.threshold, unit)}</td>
                        <td role="cell" data-label="Started" style={{ ...td, whiteSpace: 'nowrap', color: 'var(--text-secondary)' }}>
                          {new Date(a.started_at).toLocaleString('en-US', { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })}
                        </td>
                        <td role="cell" data-label="Lasted" style={{ ...td, whiteSpace: 'nowrap', color: 'var(--text-secondary)' }}>{lasted(a.started_at, a.ended_at, loadedAt)}</td>
                        <td role="cell" data-label="State" style={{ ...td, whiteSpace: 'nowrap', color: a.ended_at ? 'var(--text-muted)' : 'var(--danger)' }}>
                          {a.ended_at ? '' : '▲ '}{alertState(a)}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}</FewRows>
        )}
        <details style={{ marginTop: '12px' }}>
          <summary style={{ fontSize: '12px', color: 'var(--text-muted)', cursor: 'pointer' }}>Alert rules ({rules.length})</summary>
          <div style={{ overflowX: 'auto', marginTop: '8px' }}>
            <table role="table" className="phone-rows" style={table}>
              <thead role="rowgroup"><tr role="row"><th role="columnheader" style={th}>Watches</th><th role="columnheader" style={thNum}>Starts over</th><th role="columnheader" style={thNum}>Ends at</th><th role="columnheader" style={th}>For</th></tr></thead>
              <tbody role="rowgroup">
                {rules.map(r => (
                  <tr role="row" key={r.id}>
                    <td role="cell" style={td}>{ruleTitle(r)}<div style={{ fontSize: '11px', color: 'var(--text-muted)', fontFamily: 'var(--mono)' }}>{r.sensors}</div></td>
                    <td role="cell" data-label="Starts over" style={num}>{fmtLimit(r.sensors, r.over, r.unit)}</td>
                    <td role="cell" data-label="Ends at" style={{ ...num, color: 'var(--text-muted)' }}>{fmtLimit(r.sensors, r.clear, r.unit)}</td>
                    <td role="cell" data-label="For" style={{ ...td, color: 'var(--text-secondary)' }}>{r.minutes} {r.minutes === 1 ? 'minute' : 'minutes in a row'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      </Section>

      <ShutdownSection />
    </div>
  );
}

// The unit of an alert's sensor: its rule's, else the reading's, else none
function describeUnit(sensor: string, rules: MachineRule[], now: MachineNow): string {
  return ruleFor(sensor, rules)?.unit ?? now.sensors.find(r => r.sensor === sensor)?.unit ?? '';
}
