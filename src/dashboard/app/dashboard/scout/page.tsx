'use client';
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, api, apiFetch } from '@/lib/api';
import { ago } from '@/lib/findings';
import { keepReportPath, promptError } from '@/lib/prompts';
import {
  MAX_LIMIT,
  PAGE,
  type ScoutReport,
  type ScoutReportDetail,
  type Waiting,
  answerCandidates,
  answerParts,
  asListItem,
  filterReports,
  mayStillFinish,
  projectLabel,
  providerLabel,
  reportPath,
  reportsQuery,
  researchError,
  seconds,
} from '@/lib/scout';
import { ScansSection } from './scans-section';

// How often, and for how long, the list is checked for a report whose answer the browser lost
const POLL_MS = 15_000;
// A live question may wait on Grok (SCOUT_GROK_TIMEOUT, at most 600 seconds) before the usual
// research (about 400)
const POLL_FOR_MS = 18 * 60_000;

type ProjectChoice = { key: string; name: string };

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

function Notice({ tone, children }: { tone: 'error' | 'info'; children: ReactNode }) {
  const color = tone === 'error' ? '#EF4444' : '#3B82F6';
  return (
    <div role={tone === 'error' ? 'alert' : 'status'} style={{ marginBottom: '16px', padding: '10px 14px', borderRadius: '8px', border: `1px solid ${color}60`, background: `${color}15`, color, fontSize: '13px' }}>
      {children}
    </div>
  );
}

const smallButton = {
  padding: '6px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'transparent', color: 'var(--text-secondary)', fontSize: '12px', cursor: 'pointer',
  flexShrink: 0,
} as const;

const field = {
  padding: '8px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'var(--bg-surface)', color: 'var(--text-primary)', fontSize: '13px',
} as const;

// Keeps an answer that was good in the prompt archive on the Reuse page
function KeepAnswer({ id }: { id: string }) {
  const [state, setState] = useState<'idle' | 'busy' | 'kept'>('idle');
  const [error, setError] = useState<string | null>(null);
  const keep = async () => {
    setState('busy');
    setError(null);
    try {
      await apiFetch(keepReportPath(id), { method: 'POST' });
      setState('kept');
    } catch (e) {
      console.error(e);
      setError(e instanceof ApiError ? promptError('keep it', e.status, e.detail, 'That report is gone.') : promptError('keep it', null, null));
      setState('idle');
    }
  };
  return (
    <div style={{ marginTop: '10px', display: 'flex', gap: '10px', alignItems: 'center', flexWrap: 'wrap' }}>
      <button style={smallButton} disabled={state !== 'idle'} onClick={keep}>
        {state === 'kept' ? 'Kept on the Reuse page' : 'Keep as one that worked'}
      </button>
      {error && <span role="alert" style={{ fontSize: '12px', color: '#EF4444' }}>{error}</span>}
    </div>
  );
}

function Answer({ detail }: { detail: ScoutReportDetail }) {
  return (
    <div style={{ marginTop: '12px', paddingTop: '12px', borderTop: '1px solid var(--border)' }}>
      <div style={{ fontSize: '13px', color: 'var(--text-secondary)', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', lineHeight: 1.6 }}>
        {answerParts(detail.answer, detail.sources.length).map((part, n) => {
          if ('text' in part) return <span key={n}>{part.text}</span>;
          const source = detail.sources[part.source - 1];
          return source.url
            ? <a key={n} href={source.url} target="_blank" rel="noopener noreferrer nofollow" title={source.title} style={{ color: 'var(--accent)' }}>{part.label}</a>
            : <span key={n} title={source.title}>{part.label}</span>;
        })}
      </div>
      {detail.sources.length > 0 && (
        <ol style={{ margin: '12px 0 0', paddingLeft: '22px', fontSize: '12px', color: 'var(--text-muted)' }}>
          {detail.sources.map((s, n) => (
            <li key={n} style={{ marginBottom: '3px', overflowWrap: 'anywhere' }}>
              {s.url
                ? <a href={s.url} target="_blank" rel="noopener noreferrer nofollow" style={{ color: 'var(--accent)' }}>{s.title || s.url}</a>
                : <span>{s.title || 'not a web address'}</span>}
            </li>
          ))}
        </ol>
      )}
      <div style={{ marginTop: '10px', fontSize: '11px', color: 'var(--text-muted)' }}>
        {detail.model} · asked by {detail.requested_by}
        {detail.fallback_reason ? ` · fell back: ${detail.fallback_reason}` : ''}
      </div>
      {/* A private question is never archived */}
      {!detail.sensitive && <KeepAnswer id={detail.id} />}
    </div>
  );
}

export default function ScoutPage() {
  const [reports, setReports] = useState<ScoutReport[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [limit, setLimit] = useState(PAGE);
  const [project, setProject] = useState('all');
  const [search, setSearch] = useState('');
  const [projects, setProjects] = useState<ProjectChoice[]>([]);
  const [open, setOpen] = useState<string | null>(null);
  const [details, setDetails] = useState<Record<string, ScoutReportDetail>>({});
  const [detailError, setDetailError] = useState<string | null>(null);
  const [revealed, setRevealed] = useState<ReadonlySet<string>>(() => new Set());

  const [question, setQuestion] = useState('');
  const [askProject, setAskProject] = useState('');
  const [privateQuestion, setPrivateQuestion] = useState(false);
  // Grok first, with live web and X search. Private wins: a private question never goes to Grok
  const [liveQuestion, setLiveQuestion] = useState(false);
  const [asking, setAsking] = useState(false);
  const [askError, setAskError] = useState<string | null>(null);
  const [waiting, setWaiting] = useState<Waiting | null>(null);

  // Who is signed in: Scout stores it as who asked, so a lost answer is matched to it
  const [me, setMe] = useState<string | null>(null);
  useEffect(() => {
    api.me().then((m: { username?: string }) => setMe(m.username ?? null)).catch(console.error);
  }, []);

  useEffect(() => {
    api.getProjects().then((list: { key: string | null; name: string }[]) =>
      setProjects(list.filter(p => p.key).map(p => ({ key: p.key as string, name: p.name }))
        .sort((a, b) => a.key.localeCompare(b.key)))).catch(console.error);
  }, []);

  // Only the newest load's answer is used, so a slow older one never overwrites it
  const latestLoad = useRef(0);
  const load = useCallback((): Promise<ScoutReport[] | null> => {
    const id = ++latestLoad.current;
    return apiFetch(`/api/scout/reports${reportsQuery({ project, limit })}`).then(
      (data: ScoutReport[]) => {
        if (id !== latestLoad.current) return null;
        setReports(data);
        setLoadError(null);
        setLoading(false);
        return data;
      },
      (e: unknown) => {
        if (id !== latestLoad.current) return null;
        console.error(e);
        setLoadError('Could not load Scout reports.');
        setLoading(false);
        return null;
      },
    );
  }, [project, limit]);

  useEffect(() => { load(); }, [load]);

  // A token for the newest detail request: closing or hiding a report, or opening another,
  // makes every earlier request's answer, even an error, change nothing on screen
  const detailRequest = useRef(0);
  const closeReport = () => { detailRequest.current += 1; setOpen(null); setDetailError(null); };
  // again: open it even when it is the one already open (showReport after a new answer)
  const openReport = async (id: string, again = false) => {
    if (open === id && !again) { closeReport(); return; }
    const token = ++detailRequest.current;
    setOpen(id);
    setDetailError(null);
    if (details[id]) return;
    try {
      const detail: ScoutReportDetail = await apiFetch(reportPath(id));
      if (token !== detailRequest.current) return;
      setDetails(prev => ({ ...prev, [id]: detail }));
    } catch (e) {
      console.error(e);
      if (token !== detailRequest.current) return;
      setDetailError(e instanceof ApiError && e.status === 404 ? 'That report is gone.' : 'Could not load the report.');
    }
  };

  // Shows one report from a list of every project's newest reports, open: the filters on
  // screen may hide it, so they are cleared, and a load still in flight is dropped
  const showReport = (list: ScoutReport[], id: string, sensitive: boolean) => {
    latestLoad.current += 1;
    setProject('all');
    setSearch('');
    setLimit(PAGE);
    setReports(list);
    setLoadError(null);
    if (sensitive) setRevealed(prev => new Set(prev).add(id));
    closeReport();
    openReport(id, true);
  };

  const newestReports = (): Promise<ScoutReport[]> =>
    apiFetch(`/api/scout/reports${reportsQuery({ limit: PAGE })}`);

  // While a lost answer may still be stored, look for it now and then
  useEffect(() => {
    if (!waiting) return;
    let checking = false;
    // Set when this wait is over (answered, timed out, or replaced by a new question): a check
    // still in flight then changes nothing
    let cancelled = false;
    // The wait runs from when it starts, not from when the question went out: the request may
    // have taken minutes to fail
    const started = Date.now();
    const check = async () => {
      if (checking || cancelled) return;
      if (Date.now() - started > POLL_FOR_MS) {
        setWaiting(null);
        setAskError('Scout has not stored an answer yet. It may have failed; try asking again.');
        return;
      }
      checking = true;
      try {
        const newest = await newestReports();
        if (cancelled) return;
        for (const candidate of answerCandidates(newest, waiting)) {
          if (candidate.sensitive) {
            // Its question is only in the report itself: another private question asked
            // meanwhile is never taken for this one
            const detail: ScoutReportDetail = await apiFetch(reportPath(candidate.id));
            if (cancelled) return;
            if (detail.question !== waiting.question) continue;
            setDetails(prev => ({ ...prev, [detail.id]: detail }));
          }
          setWaiting(null);
          showReport(newest, candidate.id, candidate.sensitive);
          break;
        }
      } catch (e) {
        console.error(e);
      } finally {
        checking = false;
      }
    };
    check();
    const timer = setInterval(check, POLL_MS);
    return () => { cancelled = true; clearInterval(timer); };
    // showReport and openReport read state; the poll only needs the waiting question
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [waiting]);

  const ask = async () => {
    const text = question.trim();
    if (!text) return;
    setAsking(true);
    setAskError(null);
    setWaiting(null);
    const since = Date.now();
    // The reports already there, so an older answer to the same question is never taken for this one
    let known: string[] | null = null;
    try {
      known = (await newestReports()).map(r => r.id);
    } catch (e) {
      console.error(e);
    }
    try {
      const res: { id: string } = await apiFetch('/api/scout/research', {
        method: 'POST',
        body: JSON.stringify({
          question: text, project: askProject || null, sensitive: privateQuestion,
          live: liveQuestion && !privateQuestion,
        }),
      });
      setQuestion('');
      let newest: ScoutReport[] = reports;
      try {
        newest = await newestReports();
      } catch (e) {
        console.error(e);
      }
      // The answer is on the list even when the list could not be read again or is older
      if (!newest.some(r => r.id === res.id)) {
        try {
          const detail: ScoutReportDetail = await apiFetch(reportPath(res.id));
          setDetails(prev => ({ ...prev, [detail.id]: detail }));
          newest = [asListItem(detail), ...newest];
        } catch (e) {
          console.error(e);
        }
      }
      if (newest.some(r => r.id === res.id)) {
        showReport(newest, res.id, privateQuestion);
      } else {
        setAskError('Scout stored the answer, but this page could not load it. Refresh the list to see it.');
      }
    } catch (e) {
      console.error(e);
      const status = e instanceof ApiError ? e.status : null;
      const detail = e instanceof ApiError ? e.detail : null;
      // Who asked is how Scout's stored report is matched; without it the page does not guess
      let asker = me;
      if (asker === null) {
        try {
          asker = ((await api.me()) as { username?: string }).username ?? null;
        } catch (meError) {
          console.error(meError);
        }
      }
      // Without the reports from before the question, or who asked, a stored answer cannot be
      // told apart from an older one, so the page does not wait for it
      if (mayStillFinish(status, detail) && asker !== null && known !== null) {
        setQuestion('');
        // Scout stores who asked cut to 100 characters
        setWaiting({ question: text, sensitive: privateQuestion, since, known, requestedBy: asker.slice(0, 100) });
      } else if (mayStillFinish(status, detail)) {
        setQuestion('');
        setAskError('The answer did not reach this page. Scout may still store it: refresh the list in a few minutes.');
      } else {
        setAskError(researchError(status, detail));
      }
    }
    setAsking(false);
  };

  const shown = filterReports(reports, search);
  const labels = Array.from(new Set([...projects.map(p => p.key), ...(project === 'all' ? [] : [project])])).sort();

  if (loading) return <div style={{ color: 'var(--text-muted)', fontFamily: 'var(--mono)', fontSize: '13px' }}>Loading...</div>;

  return (
    <div>
      <div style={{ marginBottom: '20px', display: 'flex', alignItems: 'flex-start', gap: '12px' }}>
        <div style={{ flex: 1 }}>
          <h1 style={{ fontSize: '22px', fontWeight: '700', margin: '0 0 4px' }}>Scout</h1>
          <p style={{ fontSize: '13px', color: 'var(--text-muted)', margin: 0 }}>
            Web research with sources, from here or /scout in Telegram
          </p>
        </div>
        <button onClick={() => load()} style={smallButton}>Refresh</button>
      </div>

      <div style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '14px 16px', marginBottom: '20px' }}>
        <textarea
          value={question}
          onChange={e => setQuestion(e.target.value)}
          placeholder="What should Scout look into?"
          aria-label="Question for Scout"
          maxLength={2000}
          rows={3}
          disabled={asking}
          style={{ ...field, width: '100%', resize: 'vertical', boxSizing: 'border-box', fontFamily: 'inherit' }}
        />
        <div style={{ display: 'flex', gap: '12px', alignItems: 'center', marginTop: '10px', flexWrap: 'wrap' }}>
          <select value={askProject} onChange={e => setAskProject(e.target.value)} aria-label="Project" disabled={asking} style={field}>
            <option value="">No project</option>
            {projects.map(p => <option key={p.key} value={p.key}>{p.key} · {p.name}</option>)}
          </select>
          <label style={{ fontSize: '12px', color: 'var(--text-secondary)', display: 'flex', alignItems: 'center', gap: '6px', cursor: 'pointer' }}>
            <input type="checkbox" checked={privateQuestion} onChange={e => { setPrivateQuestion(e.target.checked); if (e.target.checked) setLiveQuestion(false); }} disabled={asking} />
            Private: no web search, the local model answers offline
          </label>
          <label style={{ fontSize: '12px', color: 'var(--text-secondary)', display: 'flex', alignItems: 'center', gap: '6px', cursor: privateQuestion ? 'not-allowed' : 'pointer', opacity: privateQuestion ? 0.5 : 1 }}>
            <input type="checkbox" checked={liveQuestion && !privateQuestion} onChange={e => setLiveQuestion(e.target.checked)} disabled={asking || privateQuestion} />
            Live: Grok searches the web and X (only the question goes to Grok)
          </label>
          <button
            onClick={ask}
            disabled={asking || !question.trim()}
            style={{ ...smallButton, marginLeft: 'auto', background: 'var(--accent)', borderColor: 'var(--accent)', color: '#fff', cursor: asking ? 'wait' : 'pointer', opacity: !question.trim() && !asking ? 0.5 : 1 }}
          >{asking ? 'Researching...' : 'Ask Scout'}</button>
        </div>
        {asking && (
          <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '10px 0 0' }}>
            Scout searches, reads the top pages and writes an answer. This can take a few minutes.
          </p>
        )}
      </div>

      {waiting && (
        <Notice tone="info">
          The answer is taking a while to reach this page. Scout keeps working and stores it; this list checks for it every 15 seconds.
        </Notice>
      )}
      {[askError, loadError, detailError].filter(Boolean).map(message => (
        <Notice key={message} tone="error">{message}</Notice>
      ))}

      {/* For the scans and the reports alike */}
      <div style={{ display: 'flex', gap: '8px', marginBottom: '16px', flexWrap: 'wrap', alignItems: 'center' }}>
        <Chip label="all projects" active={project === 'all'} onClick={() => setProject('all')} />
        {labels.map(k => <Chip key={k} label={k} active={project === k} onClick={() => setProject(k)} />)}
      </div>

      <ScansSection project={project} />

      <div style={{ display: 'flex', gap: '8px', marginBottom: '12px', flexWrap: 'wrap', alignItems: 'center' }}>
        <h2 style={{ fontSize: '16px', fontWeight: 600, margin: 0 }}>Reports</h2>
        <input
          value={search}
          onChange={e => setSearch(e.target.value)}
          placeholder="Search reports"
          aria-label="Search reports"
          style={{ ...field, marginLeft: 'auto', minWidth: '200px', padding: '7px 12px' }}
        />
      </div>
      {loadError && shown.length === 0 ? null : shown.length === 0 ? (
        <div style={{ padding: '32px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px', lineHeight: 1.6 }}>
          {reports.length === 0 && project === 'all'
            ? <>No Scout reports yet.<br />Ask a question above, or send /scout in Telegram.</>
            : search.trim() ? 'No loaded reports match. Search covers only the reports loaded on this page.' : 'No reports match.'}
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
          {shown.map(r => {
            const expanded = open === r.id;
            const hidden = r.sensitive && !revealed.has(r.id);
            return (
              <div key={r.id} style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '12px 16px', borderLeft: `3px solid ${r.sensitive ? '#8B5CF6' : 'var(--accent)'}` }}>
                <div style={{ display: 'flex', alignItems: 'flex-start', gap: '12px' }}>
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <button
                      onClick={() => {
                        if (hidden) {
                          setRevealed(prev => new Set(prev).add(r.id));
                          if (open !== r.id) openReport(r.id);
                          return;
                        }
                        openReport(r.id);
                      }}
                      aria-expanded={expanded}
                      style={{ background: 'none', border: 'none', padding: 0, margin: '0 0 4px', color: hidden ? 'var(--text-muted)' : 'var(--text-primary)', fontSize: '14px', fontWeight: '500', cursor: 'pointer', textAlign: 'left', maxWidth: '100%', overflowWrap: 'anywhere', display: 'block', fontStyle: hidden ? 'italic' : 'normal' }}
                    >{hidden ? 'Private question' : (r.question ?? details[r.id]?.question ?? 'Private question')}</button>
                    {!expanded && !hidden && (r.answer_preview ?? details[r.id]?.answer_preview) && (
                      <div style={{ fontSize: '12px', color: 'var(--text-secondary)', marginBottom: '4px', overflowWrap: 'anywhere' }}>{r.answer_preview ?? details[r.id]?.answer_preview}</div>
                    )}
                    <div style={{ display: 'flex', gap: '10px', fontSize: '12px', color: 'var(--text-muted)', flexWrap: 'wrap' }}>
                      <span style={{ fontFamily: 'var(--mono)', color: r.project ? 'var(--accent)' : undefined }} title={r.project?.name}>{projectLabel(r.project)}</span>
                      <span>{providerLabel(r)}</span>
                      {r.source_count > 0 && <span>{r.source_count} source{r.source_count === 1 ? '' : 's'}</span>}
                      {r.latency_ms !== null && <span>{seconds(r.latency_ms)}</span>}
                      <span>{ago(r.created_at)}</span>
                    </div>
                  </div>
                  {r.sensitive && (
                    <button style={smallButton} onClick={() => {
                      if (hidden) {
                        // Its text comes only with the report itself
                        setRevealed(prev => new Set(prev).add(r.id));
                        if (open !== r.id) openReport(r.id);
                      } else {
                        setRevealed(prev => { const next = new Set(prev); next.delete(r.id); return next; });
                        if (open === r.id) closeReport();
                      }
                    }}>{hidden ? 'Show' : 'Hide'}</button>
                  )}
                </div>
                {expanded && !hidden && details[r.id] && <Answer detail={details[r.id]} />}
                {expanded && !hidden && !details[r.id] && !detailError && (
                  <div style={{ marginTop: '10px', fontSize: '12px', color: 'var(--text-muted)' }}>Loading...</div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {reports.length >= limit && limit < MAX_LIMIT && (
        <div style={{ textAlign: 'center', marginTop: '16px' }}>
          <button style={smallButton} onClick={() => setLimit(l => Math.min(l + PAGE, MAX_LIMIT))}>Show more</button>
        </div>
      )}
      {reports.length >= MAX_LIMIT && (
        <p style={{ fontSize: '12px', color: 'var(--text-muted)', textAlign: 'center', marginTop: '12px' }}>
          Showing the newest {MAX_LIMIT} reports.
        </p>
      )}
    </div>
  );
}
