'use client';
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import ReviewSection from './review-section';
import { apiFetch } from '@/lib/api';
import {
  HEALTH_COLORS,
  LIST_LIMIT,
  PERIODS,
  type Report,
  type ReportProject,
  type ReportTask,
  ago,
  countHealth,
  headline,
  money,
  projectLabel,
  stuckCount,
  otherSpend,
  safeLink,
  SPEND_ROWS,
  usd,
} from '@/lib/reports';
import KillScoreSection from './kill-score-section';

const PRIORITY_COLORS: Record<string, string> = {
  critical: '#EF4444', high: '#F59E0B', medium: '#3B82F6', low: '#6B7280', backlog: '#4B5563',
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

function Stat({ label, value, color }: { label: string; value: ReactNode; color?: string }) {
  return (
    <div style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '14px 18px', minWidth: '110px' }}>
      <div style={{ fontSize: '22px', fontWeight: '700', fontFamily: 'var(--mono)', color: color || 'var(--text-primary)' }}>{value}</div>
      <div style={{ fontSize: '11px', color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.05em' }}>{label}</div>
    </div>
  );
}

function Section({ title, children, empty }: { title: string; children: ReactNode; empty?: string | false }) {
  return (
    <div style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '14px 16px' }}>
      <h2 style={{ fontSize: '13px', fontWeight: '600', margin: '0 0 10px', textTransform: 'uppercase', letterSpacing: '0.05em', color: 'var(--text-secondary)' }}>{title}</h2>
      {empty ? <div style={{ fontSize: '13px', color: 'var(--text-muted)' }}>{empty}</div> : children}
    </div>
  );
}

function Row({ children }: { children: ReactNode }) {
  return <div style={{ display: 'flex', gap: '10px', alignItems: 'baseline', fontSize: '13px', padding: '4px 0', flexWrap: 'wrap' }}>{children}</div>;
}

function Key({ project }: { project: ReportProject | null }) {
  return <span style={{ fontFamily: 'var(--mono)', fontSize: '12px', color: project ? 'var(--accent)' : 'var(--text-muted)' }} title={project?.name}>{projectLabel(project)}</span>;
}

function Muted({ children }: { children: ReactNode }) {
  return <span style={{ fontSize: '12px', color: 'var(--text-muted)' }}>{children}</span>;
}

function TaskRow({ task, when }: { task: ReportTask; when?: string | null }) {
  return (
    <Row>
      <Key project={task.project} />
      <span style={{ flex: 1, minWidth: 0, overflowWrap: 'anywhere' }}>{task.title}</span>
      <span style={{ fontSize: '12px', color: PRIORITY_COLORS[task.priority] || 'var(--text-muted)' }}>{task.priority}</span>
      {when !== undefined && <Muted>{ago(when)}</Muted>}
    </Row>
  );
}

// Said under a list the API cut to LIST_LIMIT, from the whole count it gave
function Capped({ shown, total, what }: { shown: number; total: number; what: string }) {
  return total > shown ? <div><Muted>The {shown} newest of {total} {what} are shown.</Muted></div> : null;
}

const smallButton = {
  padding: '6px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'transparent', color: 'var(--text-secondary)', fontSize: '12px', cursor: 'pointer',
  flexShrink: 0,
} as const;

export default function ReportsPage() {
  const router = useRouter();
  const [period, setPeriod] = useState<'day' | 'week'>('day');
  const [report, setReport] = useState<Report | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);

  // The period whose newest load failed: no longer loading, though its report is not in
  const [failedPeriod, setFailedPeriod] = useState<string | null>(null);
  // The kill scores load by themselves; this tells them that Refresh was pressed
  const [refreshes, setRefreshes] = useState(0);
  const latestLoad = useRef(0);
  const load = useCallback((): Promise<void> => {
    const id = ++latestLoad.current;
    return apiFetch(`/api/reports?period=${period}`).then(
      (body: Report) => {
        if (id !== latestLoad.current) return;
        setReport(body);
        setLoadError(null);
        setFailedPeriod(null);
        setLoading(false);
      },
      (e: unknown) => {
        if (id !== latestLoad.current) return;
        console.error(e);
        setLoadError(`Could not load the report for the last ${period}.`);
        setFailedPeriod(period);
        setLoading(false);
      },
    );
  }, [period]);

  useEffect(() => { load(); }, [load]);

  if (loading) return <div style={{ color: 'var(--text-muted)', fontFamily: 'var(--mono)', fontSize: '13px' }}>Loading...</div>;

  const r = report;
  // Just after a switch, the other period's report is still the one held: shown dimmed and
  // marked, never as if it were the period picked
  const stale = r !== null && r.period !== period;
  const health = r ? countHealth(r.projects) : { good: 0, watch: 0, attention: 0 };

  return (
    <div>
      <div style={{ marginBottom: '16px', display: 'flex', alignItems: 'flex-start', gap: '12px', flexWrap: 'wrap' }}>
        <div style={{ flex: '1 1 200px' }}>
          <h1 style={{ fontSize: '22px', fontWeight: '700', margin: '0 0 4px' }}>Reports</h1>
          <p style={{ fontSize: '13px', color: 'var(--text-muted)', margin: 0 }}>
            The daily summary, the weekly review and each project&apos;s health
          </p>
        </div>
        <div style={{ display: 'flex', alignItems: 'flex-start', gap: '12px' }}>
          {PERIODS.map(p => <Chip key={p} label={p === 'day' ? 'Last day' : 'Last week'} active={period === p} onClick={() => setPeriod(p)} />)}
          <button onClick={() => { load(); setRefreshes(n => n + 1); }} style={smallButton}>Refresh</button>
        </div>
      </div>

      {loadError && (
        <div role="alert" style={{ marginBottom: '16px', padding: '10px 14px', borderRadius: '8px', border: '1px solid #EF444460', background: '#EF444415', color: '#EF4444', fontSize: '13px' }}>
          {loadError}
        </div>
      )}

      {period === 'week' && <ReviewSection loadedAt={r?.until} />}

      {stale && r && (
        <p role="status" style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '0 0 8px' }}>
          {failedPeriod === period ? '' : `Loading the last ${period}... `}The report below is still the last {r.period}.
        </p>
      )}
      {r && (
        <div style={{ opacity: stale ? 0.5 : 1 }}>
          <p style={{ fontSize: '15px', margin: '0 0 6px' }}>{headline(r)}</p>
          <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '0 0 20px' }}>
            Worked out just now from what APEX stores.
          </p>

          <div style={{ display: 'flex', gap: '12px', marginBottom: '20px', flexWrap: 'wrap' }}>
            <Stat label="Tasks done" value={r.shipped.tasks_done_count} color="#10B981" />
            <Stat label="Forge merged" value={r.shipped.forge_merged_count} />
            {r.shipped.commits_7d !== null && <Stat label="Commits (7 days)" value={`${r.shipped.commits_7d}${r.shipped.commits_7d_capped ? '+' : ''}`} />}
            <Stat label="Model spend" value={usd(r.money.model_cost_usd)} />
            <Stat label="Needs attention" value={health.attention} color={HEALTH_COLORS.attention} />
            <Stat label="Watch" value={health.watch} color={HEALTH_COLORS.watch} />
          </div>

          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(360px, 100%), 1fr))', gap: '12px', marginBottom: '20px' }}>
            <Section title="Shipped" empty={r.shipped.tasks_done.length === 0 && r.shipped.forge_merged.length === 0 && 'Nothing finished in this period.'}>
              {r.shipped.forge_merged.map(c => (
                <Row key={c.id}>
                  <Key project={c.project} />
                  {safeLink(c.pr_url)
                    ? <a href={safeLink(c.pr_url) as string} target="_blank" rel="noopener noreferrer" style={{ color: 'var(--accent)', fontFamily: 'var(--mono)', fontSize: '12px' }}>{c.key}</a>
                    : <span style={{ fontFamily: 'var(--mono)', fontSize: '12px' }}>{c.key}</span>}
                  <span style={{ flex: 1, minWidth: 0, overflowWrap: 'anywhere' }}>{c.text}</span>
                  <Muted>{ago(c.finished_at)}</Muted>
                </Row>
              ))}
              <Capped shown={r.shipped.forge_merged.length} total={r.shipped.forge_merged_count} what="Forge merges" />
              {r.shipped.tasks_done.map(t => <TaskRow key={t.id} task={t} when={t.completed_at} />)}
              <Capped shown={r.shipped.tasks_done.length} total={r.shipped.tasks_done_count} what="tasks done" />
            </Section>

            <Section title="Stuck now" empty={stuckCount(r) === 0 && !r.stuck.stale_prs_partial && 'Nothing stuck.'}>
              {r.stuck.approvals_pending > 0 && (
                <Row>
                  <button onClick={() => router.push('/dashboard/approvals')} style={{ background: 'none', border: 'none', padding: 0, color: 'var(--accent)', fontSize: '13px', cursor: 'pointer' }}>
                    {r.stuck.approvals_pending} approval{r.stuck.approvals_pending === 1 ? '' : 's'} waiting for you
                  </button>
                  <Muted>oldest {ago(r.stuck.oldest_pending_approval_at)}</Muted>
                </Row>
              )}
              {r.stuck.ci_failing.map(p => (
                <Row key={p.id}><Key project={p} /><span>CI is failing on the default branch</span></Row>
              ))}
              {r.stuck.forge_failed.map(c => (
                <Row key={c.id}>
                  <Key project={c.project} />
                  <span style={{ fontFamily: 'var(--mono)', fontSize: '12px' }}>{c.key}</span>
                  <span style={{ flex: 1, minWidth: 0, overflowWrap: 'anywhere' }}>failed{c.error ? `: ${c.error}` : ''}</span>
                </Row>
              ))}
              {r.stuck.stale_prs.map(pr => (
                <Row key={`${pr.project.id}-${pr.number}`}>
                  <Key project={pr.project} />
                  {safeLink(pr.url)
                    ? <a href={safeLink(pr.url) as string} target="_blank" rel="noopener noreferrer" style={{ color: 'var(--accent)', fontFamily: 'var(--mono)', fontSize: '12px' }}>#{pr.number}</a>
                    : <span style={{ fontFamily: 'var(--mono)', fontSize: '12px' }}>#{pr.number}</span>}
                  <span style={{ flex: 1, minWidth: 0, overflowWrap: 'anywhere' }}>{pr.title}</span>
                  <Muted>untouched {ago(pr.updated_at)}</Muted>
                </Row>
              ))}
              {r.stuck.blocked_tasks.map(t => <TaskRow key={t.id} task={t} />)}
              {(r.stuck.blocked_count > r.stuck.blocked_tasks.length
                || r.stuck.forge_failed_count > r.stuck.forge_failed.length
                || r.stuck.stale_pr_count > r.stuck.stale_prs.length) && (
                <Muted>
                  Showing the first {LIST_LIMIT} of each: {r.stuck.blocked_count} blocked tasks, {r.stuck.forge_failed_count} failed Forge requests, {r.stuck.stale_pr_count} idle PRs in all.
                </Muted>
              )}
              {r.stuck.stale_prs_partial && (
                <Muted>Some repos' PRs were not all read (too many open, or no good read yet), so idle PRs may be missing here.</Muted>
              )}
            </Section>

            <Section title="Next up" empty={r.next_up.length === 0 && 'No critical or high tasks open.'}>
              {r.next_up.map(t => <TaskRow key={t.id} task={t} />)}
            </Section>

            <Section title="Money">
              {r.money.model_plan_usd > 0 && (
                <Row><span style={{ flex: 1 }}>On plans (list price, not paid)</span><span style={{ fontFamily: 'var(--mono)', color: 'var(--text-muted)' }}>{usd(r.money.model_plan_usd)}</span></Row>
              )}
              <Row><span style={{ flex: 1 }}>Model calls</span><span style={{ fontFamily: 'var(--mono)' }}>{r.money.model_calls}{r.money.model_failures ? ` (${r.money.model_failures} failed)` : ''}</span></Row>
              {r.money.spend_by_project.slice(0, SPEND_ROWS).map(s => (
                <Row key={s.project?.id ?? 'none'}>
                  <Key project={s.project} />
                  <span style={{ flex: 1 }} />
                  <span style={{ fontFamily: 'var(--mono)' }}>{usd(s.cost_usd)}</span>
                </Row>
              ))}
              {otherSpend(r.money) > 0 && (
                <Row><Muted>other, parked and deleted projects</Muted><span style={{ flex: 1 }} /><span style={{ fontFamily: 'var(--mono)' }}>{usd(otherSpend(r.money))}</span></Row>
              )}
              {r.money.income.length === 0
                ? <Row><span style={{ flex: 1 }}>Income</span><Muted>none recorded</Muted></Row>
                : r.money.income.map(i => (
                  <Row key={i.currency}>
                    <span style={{ flex: 1 }}>Income, net ({i.sales} sale{i.sales === 1 ? '' : 's'}{i.refunds ? `, ${i.refunds} refund${i.refunds === 1 ? '' : 's'}` : ''})</span>
                    <span style={{ fontFamily: 'var(--mono)' }}>{money(i.net_minor, i.currency)}</span>
                  </Row>
                ))}
              <Row>
                <span style={{ flex: 1 }}>Monthly costs and revenue</span>
                <span style={{ fontFamily: 'var(--mono)' }}>{usd(r.money.monthly_cost_usd)} / {usd(r.money.monthly_revenue_usd)}</span>
              </Row>
            </Section>

            <Section title="Activity">
              <Row><span style={{ flex: 1 }}>Events</span><span style={{ fontFamily: 'var(--mono)' }}>{r.activity.events}{r.activity.errors ? ` (${r.activity.errors} errors)` : ''}</span></Row>
              <Row>
                {Object.entries(r.activity.by_module).map(([m, n]) => <Muted key={m}>{m} {n}</Muted>)}
              </Row>
              <Row><span style={{ flex: 1 }}>New ideas, findings, Scout reports</span><span style={{ fontFamily: 'var(--mono)' }}>{r.intake.ideas} · {r.intake.findings} · {r.intake.scout_reports}</span></Row>
              <Row><span style={{ flex: 1 }}>Approvals asked for</span><span style={{ fontFamily: 'var(--mono)' }}>{r.intake.approvals_requested}</span></Row>
              <Row>
                <span style={{ flex: 1 }}>Machine alerts</span>
                <span style={{ fontFamily: 'var(--mono)', color: r.machine.critical_alerts ? HEALTH_COLORS.attention : undefined }}>
                  {r.machine.alerts_started}{r.machine.critical_alerts ? ` (${r.machine.critical_alerts} critical)` : ''}{r.machine.open_alerts ? `, ${r.machine.open_alerts} open now` : ''}
                </span>
              </Row>
            </Section>
          </div>

          <h2 style={{ fontSize: '16px', fontWeight: '600', margin: '0 0 10px' }}>Project health</h2>
          {r.projects.length === 0 ? (
            <div style={{ padding: '24px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px' }}>No live projects.</div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
              {r.projects.map(h => (
                <div key={h.project.id} style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '12px 16px', borderLeft: `3px solid ${HEALTH_COLORS[h.health]}` }}>
                  <div style={{ display: 'flex', gap: '12px', alignItems: 'baseline', flexWrap: 'wrap' }}>
                    <button onClick={() => router.push(`/dashboard/projects/${h.project.id}`)} style={{ background: 'none', border: 'none', padding: 0, color: 'var(--text-primary)', fontSize: '14px', fontWeight: '600', cursor: 'pointer' }}>
                      <span style={{ fontFamily: 'var(--mono)', color: 'var(--accent)', marginRight: '8px' }}>{projectLabel(h.project)}</span>{h.project.name}
                    </button>
                    <span style={{ fontSize: '12px', color: HEALTH_COLORS[h.health], fontWeight: '600' }}>{h.health}</span>
                    <Muted>{h.stage}</Muted>
                  </div>
                  {h.reasons.length > 0 && (
                    <div style={{ fontSize: '12px', color: 'var(--text-secondary)', marginTop: '4px' }}>{h.reasons.join(' · ')}</div>
                  )}
                  <div style={{ display: 'flex', gap: '14px', fontSize: '12px', color: 'var(--text-muted)', marginTop: '6px', flexWrap: 'wrap' }}>
                    <span>spec {h.completeness_score}%</span>
                    <span>{h.open_tasks} open task{h.open_tasks === 1 ? '' : 's'}</span>
                    <span>{h.open_findings} open finding{h.open_findings === 1 ? '' : 's'}</span>
                    {h.github && <span>GitHub {h.github}{h.ci ? `, CI ${h.ci}` : ''}{h.open_prs !== null ? `, ${h.open_prs} open PR${h.open_prs === 1 ? '' : 's'}` : ''}</span>}
                    {h.last_commit_at && <span>last commit {ago(h.last_commit_at)}</span>}
                    {h.doc_sync && <span>docs {h.doc_sync.replaceAll('_', ' ')}</span>}
                    <span>{usd(h.monthly_cost_usd)}/mo cost · {usd(h.monthly_revenue_usd)}/mo revenue</span>
                  </div>
                </div>
              ))}
            </div>
          )}
          {r.parked.length > 0 && (
            <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '10px 0 0' }}>
              Parked and left out, except of the money totals: {r.parked.map(projectLabel).join(', ')}
            </p>
          )}
        </div>
      )}

      {/* The same for both periods, and there also when the report itself can't be loaded */}
      <KillScoreSection refresh={refreshes} />
    </div>
  );
}
