'use client';
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react';
import { apiFetch } from '@/lib/api';
import ClaudeTokensSection from './claude-tokens-section';
import CreditWatchdogSection from './credit-watchdog-section';
import LedgerSection from './ledger-section';
import LocalWorkSection from './local-work-section';
import PurchasesSection from './purchases-section';
import {
  type Costs,
  type ItemKind,
  type ModelSpend,
  FLAG_COLORS,
  KIND_LABELS,
  KIND_ORDER,
  WINDOWS,
  costsQuery,
  countKinds,
  filterItems,
  hasIncome,
  hasNoCosts,
  hasUsdIncome,
  incompleteNote,
  incomeNote,
  itemPrice,
  netColor,
  monthlyKnown,
  projectLabel,
  projectOptions,
  runsLabel,
  sharedModels,
  sortProjects,
  sourceState,
  splitModels,
  usd,
} from '@/lib/costs';

const TONE_COLORS = {
  ok: 'var(--success)', warning: 'var(--warning)', error: '#EF4444', muted: 'var(--text-muted)',
} as const;

// New model runs are logged all the time, so the page refreshes itself this often
const REFRESH_MS = 60_000;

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

function Stat({ label, value, color, note }: { label: string; value: string; color?: string; note?: string }) {
  return (
    <div style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '14px 18px', minWidth: '130px' }}>
      <div style={{ fontSize: '22px', fontWeight: '700', fontFamily: 'var(--mono)', color: color || 'var(--text-primary)' }}>{value}</div>
      <div style={{ fontSize: '11px', color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.05em' }}>{label}</div>
      {note && <div style={{ fontSize: '11px', color: 'var(--warning)', marginTop: '2px' }}>{note}</div>}
    </div>
  );
}

function Section({ title, note, children }: { title: string; note?: string; children: ReactNode }) {
  return (
    <section style={{ marginBottom: '28px' }}>
      <h2 style={{ fontSize: '15px', fontWeight: '600', margin: '0 0 4px' }}>{title}</h2>
      {note && <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '0 0 12px' }}>{note}</p>}
      {children}
    </section>
  );
}

function Empty({ children }: { children: ReactNode }) {
  return (
    <div style={{ padding: '24px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px' }}>
      {children}
    </div>
  );
}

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

const smallButton = {
  padding: '6px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'transparent', color: 'var(--text-secondary)', fontSize: '12px', cursor: 'pointer',
  flexShrink: 0,
} as const;

function ModelTable({ rows, valueLabel }: { rows: ModelSpend[]; valueLabel: string }) {
  return (
    <div style={{ overflowX: 'auto' }}>
      <table style={table}>
        <thead>
          <tr>
            <th style={th}>Project</th>
            <th style={th}>Model</th>
            <th style={th}>Runs</th>
            <th style={thNum}>{valueLabel}</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(m => (
            <tr key={`${m.project?.id ?? 'shared'}/${m.provider}/${m.model}/${m.on_plan}`}>
              <td style={{ ...td, fontFamily: 'var(--mono)', color: m.project ? 'var(--text-secondary)' : 'var(--warning)' }}>
                {projectLabel(m.project)}{m.project?.deleted ? ' (deleted)' : ''}
              </td>
              <td style={td}>
                <span style={{ color: 'var(--text-muted)' }}>{m.provider} / </span>{m.model}
              </td>
              <td style={{ ...td, color: 'var(--text-muted)', fontSize: '12px' }}>{runsLabel(m)}</td>
              <td style={num}>{usd(m.cost_usd)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default function CostsPage() {
  const [data, setData] = useState<Costs | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  // Each load takes a number; only the newest one's answer is used, so a slow older answer
  // (from the timer, Refresh or another window) never overwrites a newer one
  const latestLoad = useRef(0);
  const [days, setDays] = useState(30);
  const [kind, setKind] = useState<ItemKind | 'all'>('all');
  const [project, setProject] = useState('all');

  // State is set only in the promise's callbacks, after the answer arrives
  const load = useCallback((span: number): Promise<void> => {
    const id = ++latestLoad.current;
    return apiFetch(`/api/costs${costsQuery({ days: span })}`)
      .then((body: Costs) => {
        if (id !== latestLoad.current) return;
        setData(body);
        setLoadError(null);
      })
      .catch(e => {
        if (id !== latestLoad.current) return;
        console.error(e);
        setLoadError('Could not load costs.');
      })
      .finally(() => {
        if (id === latestLoad.current) setLoading(false);
      });
  }, []);

  useEffect(() => {
    load(days);
    const timer = setInterval(() => {
      if (document.visibilityState === 'visible') load(days);
    }, REFRESH_MS);
    return () => clearInterval(timer);
  }, [days, load]);

  // A save in Ledger ends some time after it starts, and another window can be chosen meanwhile:
  // the reload after it is of the window chosen by then
  const chosenDays = useRef(days);
  useEffect(() => { chosenDays.current = days; }, [days]);
  const reloadAfterSave = useCallback(() => { load(chosenDays.current); }, [load]);

  if (loading) return <div style={{ color: 'var(--text-muted)', fontFamily: 'var(--mono)', fontSize: '13px' }}>Loading...</div>;

  const header = (
    <div style={{ marginBottom: '20px', display: 'flex', alignItems: 'flex-start', gap: '12px' }}>
      <div style={{ flex: 1 }}>
        <h1 style={{ fontSize: '22px', fontWeight: '700', margin: '0 0 4px' }}>Costs</h1>
        <p style={{ fontSize: '13px', color: 'var(--text-muted)', margin: 0 }}>
          What each project costs, the services it pays for, what models cost it, and what came in
        </p>
      </div>
      <button onClick={() => load(days)} style={smallButton}>Refresh</button>
    </div>
  );
  const errorBox = loadError && (
    <div role="alert" style={{ marginBottom: '16px', padding: '10px 14px', borderRadius: '8px', border: '1px solid #EF444460', background: '#EF444415', color: '#EF4444', fontSize: '13px' }}>
      {loadError}
    </div>
  );

  // A failed first load shows only the error, never an empty page that looks like no costs
  if (!data) return <div>{header}{errorBox}</div>;

  const shownDays = data.days;
  const projects = sortProjects(data.projects);
  const knownMonthly = data.projects.reduce((sum, r) => sum + monthlyKnown(r), 0);
  const items = filterItems(data.items, { kind, project });
  const kinds = countKinds(data.items);
  const { paid, plan } = splitModels(data.models);
  const shared = sharedModels(data.models);
  const incomplete = incompleteNote(data.projects);
  const live = projectOptions(data.projects);
  // A chosen project that has gone since (deleted) stays a chip, so the filter can be cleared
  const options = project === 'all' || live.includes(project) ? live : [...live, project];

  return (
    <div>
      {header}

      <div style={{ display: 'flex', gap: '8px', marginBottom: '16px', flexWrap: 'wrap', alignItems: 'center' }}>
        <span style={{ fontSize: '12px', color: 'var(--text-muted)' }}>Model spend and income over</span>
        {WINDOWS.map(w => <Chip key={w} label={`${w} days`} active={days === w} onClick={() => setDays(w)} />)}
        {/* A failed load is not still loading: its error shows instead, over the older data */}
        {days !== shownDays && !loadError && <span style={{ fontSize: '12px', color: 'var(--text-muted)' }}>Loading {days} days...</span>}
      </div>

      <div style={{ display: 'flex', gap: '12px', marginBottom: '20px', flexWrap: 'wrap' }}>
        <Stat label="Known cost a month" value={usd(knownMonthly)} />
        <Stat label={`Income, net, ${shownDays}d`} value={usd(data.totals.income.net_usd)} color={netColor(data.totals.income.net_usd)} />
        <Stat label={`Paid to models, ${shownDays}d`} value={usd(data.totals.model_paid_usd)} color="var(--accent)" note={data.totals.model_paid_incomplete ? 'not all read yet' : undefined} />
        <Stat label={`Plan runs at list price, ${shownDays}d`} value={usd(data.totals.model_plan_usd)} color="var(--text-muted)" />
        <Stat label={`Shared model spend, ${shownDays}d`} value={usd(data.totals.shared_model_paid_usd)} color="var(--warning)" />
      </div>

      {errorBox}

      <Section title="By project" note="Monthly figures come from each project's docs, which Ledger keeps to its own: costs once none is unknown, and income where it reads Stripe or Gumroad (the last 30 days, net). Model spend and income are for the window above.">
        {projects.length === 0 ? <Empty>No projects yet.</Empty> : (
          <div style={{ overflowX: 'auto' }}>
            <table style={table}>
              <thead>
                <tr>
                  <th style={th}>Project</th>
                  <th style={thNum}>Estimate a month</th>
                  <th style={thNum}>Items a month</th>
                  <th style={thNum}>Income a month</th>
                  <th style={thNum}>Income, net</th>
                  <th style={thNum}>Models paid</th>
                  <th style={thNum}>Plan runs</th>
                </tr>
              </thead>
              <tbody>
                {projects.map(r => (
                  <tr key={r.project.id} style={{ opacity: hasNoCosts(r) ? 0.6 : 1 }}>
                    <td style={td}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
                        <span title={`cost efficiency: ${r.cost_efficiency_flag}`} style={{ width: '8px', height: '8px', borderRadius: '50%', background: FLAG_COLORS[r.cost_efficiency_flag] || '#6B7280', flexShrink: 0 }} />
                        <span style={{ fontFamily: 'var(--mono)', fontSize: '12px', color: 'var(--text-secondary)' }}>{projectLabel(r.project)}</span>
                        <span>{r.project.name}</span>
                        <span style={{ fontSize: '11px', color: 'var(--text-muted)' }}>{r.stage}</span>
                      </div>
                    </td>
                    <td style={num}>{usd(r.monthly_cost_usd)}</td>
                    <td style={num}>
                      {usd(r.items_monthly_usd)}
                      {r.per_use_items > 0 && <div style={{ fontSize: '11px', color: 'var(--text-muted)' }}>+ {r.per_use_items} per use</div>}
                    </td>
                    <td style={{ ...num, color: 'var(--text-muted)' }}>{usd(r.monthly_revenue_usd)}</td>
                    <td style={{ ...num, color: netColor(r.income.net_usd) }}>
                      {usd(r.income.net_usd)}
                      {incomeNote(r.income) && <div style={{ fontSize: '11px', color: 'var(--text-muted)' }}>{incomeNote(r.income)}</div>}
                    </td>
                    <td style={num}>
                      {usd(r.model_paid_usd)}
                      {r.model_paid_incomplete && <div style={{ fontSize: '11px', color: 'var(--warning)' }}>not all read yet</div>}
                    </td>
                    <td style={{ ...num, color: 'var(--text-muted)' }}>{usd(r.model_plan_usd)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>

      <Section title={`Income, last ${shownDays} days`} note="Read every hour from Stripe and Gumroad, read only. Amounts are what reached each account; refunds and disputes count against it.">
        {data.income_sources.length === 0 && !hasIncome(data.totals.income) ? (
          <Empty>
            Stripe and Gumroad are not read yet. Add LEDGER_STRIPE_KEYS (restricted keys) or
            LEDGER_GUMROAD_TOKEN to APEX&apos;s .env and restart the API.
          </Empty>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
            <div style={{ display: 'flex', gap: '12px', flexWrap: 'wrap' }}>
              <Stat label="Sales" value={usd(data.totals.income.sales_usd)} color="var(--success)" />
              <Stat label="Refunds and disputes" value={usd(data.totals.income.refunds_usd)} color="var(--warning)" />
              <Stat label="Fees kept" value={usd(data.totals.income.fees_usd)} color="var(--text-muted)" />
              <Stat label="Net" value={usd(data.totals.income.net_usd)} color={netColor(data.totals.income.net_usd)} />
              {hasUsdIncome(data.totals.shared_income) && (
                <Stat label="Of it shared (no project)" value={usd(data.totals.shared_income.net_usd)} color="var(--warning)" />
              )}
            </div>
            {data.totals.shared_income.other_currency > 0 && (
              <p style={{ margin: 0, fontSize: '12px', color: 'var(--warning)' }}>
                {data.totals.shared_income.other_currency} shared (no project) in another currency
              </p>
            )}
            {incomeNote(data.totals.income) && (
              <p style={{ margin: 0, fontSize: '12px', color: 'var(--text-muted)' }}>{incomeNote(data.totals.income)}</p>
            )}
            <div style={{ overflowX: 'auto' }}>
              <table style={table}>
                <thead>
                  <tr>
                    <th style={th}>Source</th>
                    <th style={th}>Last read</th>
                  </tr>
                </thead>
                <tbody>
                  {data.income_sources.map(s => {
                    const state = sourceState(s);
                    return (
                      <tr key={`${s.source}/${s.account}`}>
                        <td style={td}>{s.name}</td>
                        <td style={{ ...td, color: TONE_COLORS[state.tone], fontSize: '12px' }}>{state.label}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </Section>

      <Section title="Cost items" note="Subscriptions, one-time buys and pay-per-use costs from each project's costs section.">
        <div style={{ display: 'flex', gap: '8px', marginBottom: '10px', flexWrap: 'wrap' }}>
          <Chip label={`all (${data.items.length})`} active={kind === 'all'} onClick={() => setKind('all')} />
          {KIND_ORDER.filter(k => kinds[k] > 0 || kind === k).map(k => (
            <Chip key={k} label={`${KIND_LABELS[k]} (${kinds[k]})`} active={kind === k} onClick={() => setKind(k)} />
          ))}
        </div>
        {(options.length > 1 || project !== 'all') && (
          <div style={{ display: 'flex', gap: '8px', marginBottom: '12px', flexWrap: 'wrap' }}>
            <Chip label="all projects" active={project === 'all'} onClick={() => setProject('all')} />
            {options.map(p => <Chip key={p} label={p} active={project === p} onClick={() => setProject(p)} />)}
          </div>
        )}
        {items.length === 0 ? (
          <Empty>
            {data.items.length === 0
              ? "No cost items yet. Add them to the costs section of a project's docs."
              : 'No cost items match these filters.'}
          </Empty>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table style={table}>
              <thead>
                <tr>
                  <th style={th}>Item</th>
                  <th style={th}>Project</th>
                  <th style={th}>Kind</th>
                  <th style={th}>Price</th>
                  <th style={thNum}>A month</th>
                </tr>
              </thead>
              <tbody>
                {items.map(item => (
                  <tr key={item.id}>
                    <td style={td}>
                      {item.name}
                      {(item.billing_date || item.notes) && (
                        <div style={{ fontSize: '11px', color: 'var(--text-muted)' }}>
                          {[item.billing_date && `billed ${item.billing_date}`, item.notes].filter(Boolean).join(' · ')}
                        </div>
                      )}
                    </td>
                    <td style={{ ...td, fontFamily: 'var(--mono)', fontSize: '12px', color: 'var(--text-secondary)' }}>{projectLabel(item.project)}</td>
                    <td style={{ ...td, color: 'var(--text-secondary)' }}>{KIND_LABELS[item.kind] ?? item.kind}</td>
                    <td style={td}>{itemPrice(item)}</td>
                    <td style={num}>{usd(item.monthly_usd)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>

      <Section title="Vendors" note="Active services each project uses, with the monthly cost written for them.">
        {data.services.length === 0 ? <Empty>No services listed yet. Add them to a project&apos;s services section.</Empty> : (
          <div style={{ overflowX: 'auto' }}>
            <table style={table}>
              <thead>
                <tr>
                  <th style={th}>Service</th>
                  <th style={th}>Project</th>
                  <th style={th}>Tier</th>
                  <th style={thNum}>A month</th>
                </tr>
              </thead>
              <tbody>
                {data.services.map(s => (
                  <tr key={s.id}>
                    <td style={td}>
                      {s.name}
                      {s.criticality && <span style={{ marginLeft: '8px', fontSize: '11px', color: 'var(--text-muted)' }}>{s.criticality}</span>}
                    </td>
                    <td style={{ ...td, fontFamily: 'var(--mono)', fontSize: '12px', color: 'var(--text-secondary)' }}>{projectLabel(s.project)}</td>
                    <td style={{ ...td, color: 'var(--text-secondary)' }}>{s.tier || '—'}</td>
                    <td style={num}>{usd(s.monthly_cost_usd)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>

      <Section title={`Model spend, last ${shownDays} days`} note="Every model call APEX logs, paid through LiteLLM or on a plan, and what the projects' own API keys cost.">
        {incomplete && <p style={{ fontSize: '12px', color: 'var(--warning)', margin: '0 0 12px' }}>{incomplete}</p>}
        {data.models.length === 0 ? <Empty>No model runs in the last {shownDays} days.</Empty> : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
            <div>
              <h3 style={{ fontSize: '13px', fontWeight: '600', margin: '0 0 8px', color: 'var(--text-secondary)' }}>Paid</h3>
              {paid.length === 0 ? <Empty>No paid model runs in this window.</Empty> : <ModelTable rows={paid} valueLabel="Cost" />}
            </div>
            <div>
              <h3 style={{ fontSize: '13px', fontWeight: '600', margin: '0 0 4px', color: 'var(--text-secondary)' }}>On a plan</h3>
              <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '0 0 8px' }}>
                Claude Code, Forge Lite and Grok run on their own logins. Their cost is the list price the run reported; nothing extra was paid.
              </p>
              {plan.length === 0 ? <Empty>No runs on a plan in this window.</Empty> : <ModelTable rows={plan} valueLabel="List price" />}
            </div>
          </div>
        )}
      </Section>

      <Section title="Model budgets, last 30 days" note="The credit watchdog: what each project spends on each model against its budget a month, whatever the window above, and which cheaper model could take the work.">
        <CreditWatchdogSection refresh={data.since} />
      </Section>

      <Section title="Work this PC could do" note="At night, while nothing else wants the GPU, the models on this PC do made-up sample jobs of each kind of work. This is how well they do them, next to Claude. It only recommends: no job is moved.">
        <LocalWorkSection refresh={data.since} />
      </Section>

      <Section title={`Claude Code tokens, last ${shownDays} days`} note="Every Claude Code run on the build node (Forge, the worker, Remote Control, Duet and your own sessions), from its session logs and its live metrics. Token counts only, never the prompts or code.">
        <ClaudeTokensSection days={shownDays} refresh={data.since} />
      </Section>

      <Section title="Bought once" note="A tool, a part, a domain paid for years: booked here, with /bought, or from a receipt sent to Austin. In none of the monthly figures, and booking one pays nothing.">
        <PurchasesSection projects={data.projects.flatMap(r => r.project.key ?? []).sort()} refresh={data.since} />
      </Section>

      <Section title="Shared costs" note="Costs that belong to no one project.">
        {shared.length > 0 && <div style={{ marginBottom: '12px' }}><ModelTable rows={shared} valueLabel="Cost" /></div>}
        {shared.length === 0 && <Empty>No paid model runs without a project in the last {shownDays} days.</Empty>}
        <p style={{ margin: '10px 0 0', fontSize: '12px', color: 'var(--text-muted)' }}>
          Shared subscriptions are in Ledger below: a vendor no project uses, or the part of one no project takes.
        </p>
      </Section>

      <Section title="Ledger: costs, dependencies and status" note="Every project with what it depends on, what that costs, and what is still unknown.">
        <LedgerSection days={shownDays} refresh={data.since} onSaved={reloadAfterSave} />
      </Section>
    </div>
  );
}
