'use client';
// Ledger's register on the Costs page: every project's costs, dependencies and status, the
// vendors behind them, renewals coming up, and what is still unknown. Hunter keeps the vendors
// here; nothing on this page pays, changes or cancels anything at a vendor.
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, apiFetch } from '@/lib/api';
import { usd } from '@/lib/costs';
import {
  BILLING,
  BILLING_LABELS,
  CATEGORIES,
  type Ledger,
  type LedgerVendor,
  MONEY_LABELS,
  MONEY_TONES,
  VENDOR_STATUSES,
  type VendorBody,
  type VendorForm,
  emptyVendorForm,
  monthlyText,
  diffUses,
  partlySaved,
  perMonth,
  priceText,
  projectLabel,
  removedAlready,
  renewalText,
  saveError,
  usedByText,
  docsFixPath,
  vendorBodyOf,
  vendorFormOf,
  vendorPath,
  vendorUses,
} from '@/lib/ledger';

const TONE_COLORS = {
  ok: 'var(--success)', warning: 'var(--warning)', error: '#EF4444', muted: 'var(--text-muted)',
} as const;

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
const primaryButton = { ...smallButton, background: 'var(--accent)', borderColor: 'var(--accent)', color: '#fff' } as const;
const input = {
  padding: '8px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'var(--bg-surface)', color: 'var(--text-primary)', fontSize: '13px', fontFamily: 'inherit',
} as const;

function Sub({ title, note, children }: { title: string; note?: string; children: ReactNode }) {
  return (
    <div style={{ marginBottom: '20px' }}>
      <h3 style={{ fontSize: '13px', fontWeight: '600', margin: '0 0 4px', color: 'var(--text-secondary)' }}>{title}</h3>
      {note && <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '0 0 8px' }}>{note}</p>}
      {children}
    </div>
  );
}

function Empty({ children }: { children: ReactNode }) {
  return (
    <div style={{ padding: '18px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px', border: '1px dashed var(--border)', borderRadius: '10px' }}>
      {children}
    </div>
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

function VendorEditor({ initial, saving, error, onSave, onCancel }: {
  initial: VendorForm;
  saving: boolean;
  error: string | null;
  onSave: (form: VendorForm) => void;
  onCancel: () => void;
}) {
  const [form, setForm] = useState(initial);
  const set = (key: keyof VendorForm) => (e: { target: { value: string } }) =>
    setForm(prev => ({ ...prev, [key]: e.target.value }));
  return (
    <div style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '14px 16px', marginBottom: '16px' }}>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: '12px' }}>
        <Field label="Name"><input value={form.name} onChange={set('name')} maxLength={100} placeholder="Railway" style={input} /></Field>
        <Field label="What it does">
          <select value={form.category} onChange={set('category')} style={input}>
            {CATEGORIES.map(c => <option key={c} value={c}>{c}</option>)}
          </select>
        </Field>
        <Field label="Plan"><input value={form.plan} onChange={set('plan')} maxLength={100} placeholder="Hobby" style={input} /></Field>
        <Field label="Bills">
          <select value={form.billing} onChange={set('billing')} style={input}>
            <option value="">not known yet</option>
            {BILLING.map(b => <option key={b} value={b}>{BILLING_LABELS[b]}</option>)}
          </select>
        </Field>
        <Field label="Amount (USD)"><input value={form.amount_usd} onChange={set('amount_usd')} inputMode="decimal" placeholder="not known yet" style={input} /></Field>
        <Field label="Renews or trial ends"><input type="date" value={form.renews_on} onChange={set('renews_on')} style={input} /></Field>
        <Field label="Status">
          <select value={form.status} onChange={set('status')} style={input}>
            {VENDOR_STATUSES.map(s => <option key={s} value={s}>{s}</option>)}
          </select>
        </Field>
        <Field label="Used by (keys; a share like 60%, or planned)">
          <input value={form.uses} onChange={set('uses')} placeholder="GGD, DCL 60%, VLF planned" style={input} />
        </Field>
        <Field label="Notes" wide>
          <textarea value={form.notes} onChange={set('notes')} rows={2} maxLength={5000} style={{ ...input, resize: 'vertical' }} />
        </Field>
      </div>
      <p style={{ fontSize: '12px', color: 'var(--text-muted)', margin: '10px 0 0' }}>
        Saving also updates the projects&apos; monthly costs on every page, and their docs&apos; lines for this vendor where they had its old cost. Leave a value empty when you don&apos;t know it: Ledger lists it to fill in and never guesses. Projects without a share split what is left evenly; a vendor nobody uses is shared.
      </p>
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

// refresh: changes whenever the Costs page reloads (its timer or Refresh), so Ledger reloads too.
// onSaved: called after a change here, which moves figures in the rest of the page as well
export default function LedgerSection({ days, refresh, onSaved }: { days: number; refresh?: string; onSaved?: () => void }) {
  const [data, setData] = useState<Ledger | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  // null: no form; 'new': adding; otherwise the id being edited
  const [editing, setEditing] = useState<string | null>(null);
  const [editBase, setEditBase] = useState<VendorForm | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [open, setOpen] = useState<string | null>(null);
  // The docs line being set to Ledger's figure, by the path it saves to
  const [settling, setSettling] = useState<string | null>(null);
  const latestLoad = useRef(0);

  const load = useCallback((span: number): Promise<void> => {
    const id = ++latestLoad.current;
    return apiFetch(`/api/ledger?days=${span}`).then(
      (body: Ledger) => {
        if (id !== latestLoad.current) return;
        setData(body);
        setLoadError(null);
      },
      (e: unknown) => {
        if (id !== latestLoad.current) return;
        console.error(e);
        setLoadError('Could not load the Ledger register.');
      },
    );
  }, []);

  useEffect(() => { load(days); }, [load, days, refresh]);

  // After a change here: the window shown by now, which can be another one than when it started
  const shownDays = useRef(days);
  useEffect(() => { shownDays.current = days; }, [days]);
  const reload = async () => {
    await load(shownDays.current);
    onSaved?.();
  };

  const startEdit = (vendor: LedgerVendor | null) => {
    if (!data) return;
    const form = vendor ? vendorFormOf(vendor, data) : emptyVendorForm();
    setEditing(vendor ? vendor.id : 'new');
    setEditBase(form);
    setFormError(null);
  };

  const save = async (form: VendorForm) => {
    if (!data) return;
    const isNew = editing === 'new';
    const next = vendorBodyOf(form);
    if ('error' in next) { setFormError(next.error); return; }
    setSaving(true);
    setFormError(null);
    // An edit is several calls, each saved on its own: count those that went through, so a
    // failure part way says that the rest of the edit was saved
    let landed = 0;
    try {
      if (isNew) {
        await apiFetch(vendorPath(), {
          method: 'POST',
          body: JSON.stringify({ ...next.body, projects: next.uses.map(u => ({ project: u.key, status: u.status, share_pct: u.share_pct })) }),
        });
      } else if (editing) {
        // Only the fields that changed, so a vendor nobody edited keeps its seeded mark
        const before = editBase ? vendorBodyOf(editBase) : null;
        const changed: Partial<VendorBody> = {};
        for (const key of Object.keys(next.body) as (keyof VendorBody)[]) {
          if (!before || 'error' in before || before.body[key] !== next.body[key]) {
            (changed as Record<string, unknown>)[key] = next.body[key];
          }
        }
        if (Object.keys(changed).length) {
          await apiFetch(vendorPath(editing), { method: 'PATCH', body: JSON.stringify(changed) });
          landed++;
        }
        for (const change of diffUses(vendorUses(data, editing), next.uses)) {
          try {
            await apiFetch(vendorPath(editing, change.key), change.action === 'put'
              ? { method: 'PUT', body: JSON.stringify(change.body) }
              : { method: 'DELETE' });
            landed++;
          } catch (e) {
            // Taken off already (another window): done, go on with the rest
            if (e instanceof ApiError && removedAlready(change, e.status, e.detail)) continue;
            throw e;
          }
        }
      }
      setEditing(null);
    } catch (e) {
      console.error(e);
      const status = e instanceof ApiError ? e.status : null;
      const message = partlySaved(saveError(status, e instanceof ApiError ? e.detail : null), landed);
      if (status === 404) {
        setActionError(message);
        setEditing(null);
      } else {
        setFormError(message);
      }
    }
    setSaving(false);
    await reload();
  };

  const takeLedgersFigure = async (path: string) => {
    setActionError(null);
    setSettling(path);
    try {
      await apiFetch(path, { method: 'POST' });
    } catch (e) {
      console.error(e);
      setActionError(saveError(e instanceof ApiError ? e.status : null, e instanceof ApiError ? e.detail : null));
    }
    setSettling(null);
    await reload();
  };

  const remove = async (vendor: LedgerVendor) => {
    if (!window.confirm(`Take "${vendor.name}" out of the register, with every project's use of it? To keep the record, set its status to cancelled instead.`)) return;
    setActionError(null);
    try {
      await apiFetch(vendorPath(vendor.id), { method: 'DELETE' });
    } catch (e) {
      console.error(e);
      if (!(e instanceof ApiError && e.status === 404)) setActionError(`Could not remove "${vendor.name}".`);
    }
    if (editing === vendor.id) setEditing(null);
    await reload();
  };

  if (loadError && !data) return <Empty>{loadError}</Empty>;
  if (!data) return <Empty>Loading the register...</Empty>;

  const vendorById = new Map(data.vendors.map(v => [v.id, v]));
  const editingVendor = editing && editing !== 'new' ? vendorById.get(editing) ?? null : null;

  return (
    <div>
      {loadError && <div role="alert" style={{ marginBottom: '10px', color: '#EF4444', fontSize: '13px' }}>{loadError}</div>}
      {actionError && <div role="alert" style={{ marginBottom: '10px', color: '#EF4444', fontSize: '13px' }}>{actionError}</div>}

      <Sub title={`To fill in (${data.gaps.length})`} note="What Ledger can't know until you say. Each one names its vendor or project; open the vendor below to fill it in.">
        {data.gaps.length === 0 ? <Empty>Nothing to fill in.</Empty> : (
          <ul style={{ margin: 0, paddingLeft: '18px', fontSize: '13px', lineHeight: 1.7 }}>
            {data.gaps.map((g, i) => {
              const v = g.vendor_id ? vendorById.get(g.vendor_id) : undefined;
              const fix = docsFixPath(data, g);
              return (
                <li key={`${g.field}/${g.vendor_id ?? ''}/${g.project?.id ?? ''}/${i}`}>
                  {g.text}{' '}
                  {v && <button style={{ ...smallButton, padding: '2px 8px', fontSize: '11px' }} onClick={() => startEdit(v)}>{fix ? 'Change Ledger' : 'Fill in'}</button>}
                  {fix && (
                    <button style={{ ...smallButton, padding: '2px 8px', fontSize: '11px', marginLeft: '6px' }} disabled={settling !== null} onClick={() => takeLedgersFigure(fix)}>
                      {settling === fix ? 'Saving...' : "Use Ledger's figure in the docs"}
                    </button>
                  )}
                </li>
              );
            })}
          </ul>
        )}
      </Sub>

      {data.renewals.length > 0 && (
        <Sub title="Renewals in the next 30 days" note="From each vendor's renewal or trial-end date.">
          <ul style={{ margin: 0, paddingLeft: '18px', fontSize: '13px', lineHeight: 1.7 }}>
            {data.renewals.map(r => (
              <li key={r.vendor_id} style={{ color: r.days < 0 ? 'var(--warning)' : undefined }}>
                {r.vendor}: {r.renews_on}, {renewalText(r.days)}{r.amount_usd !== null ? ` (${usd(r.amount_usd)})` : ''}
              </li>
            ))}
          </ul>
        </Sub>
      )}

      <Sub title="Every project" note={`Every figure is a month: vendor and docs costs as billed, and paid model spend and net income from the last ${data.days} days scaled to 30 days (hover for the window's own figures). Open a project for what it depends on.`}>
        {data.projects.length === 0 ? <Empty>No projects yet.</Empty> : (
          <div style={{ overflowX: 'auto' }}>
            <table style={table}>
              <thead>
                <tr>
                  <th style={th}>Project</th>
                  <th style={th}>Stage</th>
                  <th style={th}>Money</th>
                  <th style={thNum}>Vendors</th>
                  <th style={thNum}>Docs</th>
                  <th style={thNum}>Models</th>
                  <th style={thNum}>Income</th>
                  <th style={thNum}>Net</th>
                </tr>
              </thead>
              <tbody>
                {data.projects.map(p => {
                  const isOpen = open === p.project.id;
                  return [
                    <tr key={p.project.id}>
                      <td style={td}>
                        <button
                          onClick={() => setOpen(isOpen ? null : p.project.id)}
                          aria-expanded={isOpen}
                          aria-label={`${isOpen ? 'Hide' : 'Show'} what ${p.project.name} depends on`}
                          style={{ background: 'none', border: 'none', padding: 0, cursor: 'pointer', color: 'inherit', font: 'inherit', textAlign: 'left' }}
                        >
                          <span aria-hidden="true" style={{ color: 'var(--text-muted)' }}>{isOpen ? '▾' : '▸'} </span>
                          <span style={{ fontFamily: 'var(--mono)', color: 'var(--text-secondary)' }}>{projectLabel(p.project)}</span>{' '}
                          {p.project.name}
                        </button>
                        {p.status.status_note && <div style={{ fontSize: '12px', color: 'var(--text-muted)' }}>{p.status.status_note}</div>}
                      </td>
                      <td style={{ ...td, color: 'var(--text-muted)' }}>{p.status.stage}</td>
                      <td style={{ ...td, color: TONE_COLORS[MONEY_TONES[p.status.money]] }}>
                        {MONEY_LABELS[p.status.money]}{p.unknown ? ` (${p.unknown} unknown)` : ''}
                      </td>
                      <td style={num}>{usd(p.vendors_monthly_usd)}</td>
                      <td style={num}>{usd(p.docs_monthly_usd)}</td>
                      <td style={num} title={`${usd(p.model_paid_usd)} in the last ${data.days} days`}>{usd(perMonth(p.model_paid_usd, data.days))}</td>
                      <td style={num} title={`${usd(p.income_net_usd)} in the last ${data.days} days`}>{p.has_income ? usd(perMonth(p.income_net_usd, data.days)) : '—'}</td>
                      <td style={{ ...num, color: p.net_usd < 0 ? '#EF4444' : undefined }}>{usd(p.net_usd)}</td>
                    </tr>,
                    isOpen && (
                      <tr key={`${p.project.id}/deps`}>
                        <td style={{ ...td, background: 'var(--bg-base, transparent)' }} colSpan={8}>
                          {p.dependencies.length === 0 ? (
                            <span style={{ color: 'var(--text-muted)' }}>No vendors in the register for {p.project.name}.{p.docs_monthly_usd ? ' Its docs list the costs above.' : ''}</span>
                          ) : (
                            <ul style={{ margin: 0, paddingLeft: '18px', lineHeight: 1.7 }}>
                              {p.dependencies.map(d => (
                                <li key={d.vendor_id}>
                                  <strong>{d.vendor}</strong> ({d.category}){d.purpose ? `: ${d.purpose}` : ''}{' · '}
                                  {d.criticality}{' · '}
                                  {d.status === 'planned' ? 'planned' : `${monthlyText(d.monthly_usd)} a month (${Math.round(d.share_pct)}%)`}
                                  {d.vendor_status !== 'active' && d.status !== 'planned' ? ` · ${d.vendor_status}` : ''}
                                  {d.docs_differ && <span style={{ color: 'var(--warning)' }}>{` · docs say ${usd(d.docs_monthly_usd)}`}</span>}
                                </li>
                              ))}
                            </ul>
                          )}
                          {p.docs_covered > 0 && (
                            <div style={{ marginTop: '6px', fontSize: '12px', color: 'var(--text-muted)' }}>
                              {p.docs_covered} of its docs&apos; cost lines name a vendor above, so they are counted once, under Vendors.
                            </div>
                          )}
                        </td>
                      </tr>
                    ),
                  ];
                })}
              </tbody>
            </table>
          </div>
        )}
      </Sub>

      <Sub title={`Vendors (${data.vendors.length})`} note={`Every vendor, subscription and service in the register: ${usd(data.totals.vendors_monthly_usd)} a month known, ${usd(data.totals.shared_monthly_usd)} of it shared.${data.totals.unknown ? ` ${data.totals.unknown} not known yet.` : ''}`}>
        <div style={{ display: 'flex', justifyContent: 'flex-end', marginBottom: '10px' }}>
          <button style={primaryButton} onClick={() => startEdit(null)} disabled={editing !== null}>Add a vendor</button>
        </div>
        {editing === 'new' && editBase && (
          <VendorEditor key="new" initial={editBase} saving={saving} error={formError} onSave={save} onCancel={() => setEditing(null)} />
        )}
        {editingVendor && editBase && (
          <VendorEditor key={editingVendor.id} initial={editBase} saving={saving} error={formError} onSave={save} onCancel={() => setEditing(null)} />
        )}
        {data.vendors.length === 0 ? (
          <Empty>No vendors yet. Add them here, or run <code>python -m src.ledger seed</code> on the PC for the ones APEX already knows.</Empty>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table style={table}>
              <thead>
                <tr>
                  <th style={th}>Vendor</th>
                  <th style={th}>Price</th>
                  <th style={thNum}>A month</th>
                  <th style={th}>Status</th>
                  <th style={th}>Used by</th>
                  <th style={th} />
                </tr>
              </thead>
              <tbody>
                {data.vendors.map(v => (
                  <tr key={v.id}>
                    <td style={td}>
                      {v.name}
                      <div style={{ fontSize: '12px', color: 'var(--text-muted)' }}>
                        {v.category}{v.plan ? ` · ${v.plan}` : ''}{v.renews_on ? ` · renews ${v.renews_on}` : ''}
                      </div>
                    </td>
                    <td style={{ ...td, color: v.monthly_usd === null ? 'var(--warning)' : 'var(--text-secondary)' }}>{priceText(v)}</td>
                    <td style={num}>{monthlyText(v.monthly_usd)}</td>
                    <td style={{ ...td, color: v.status === 'active' ? 'var(--text-secondary)' : 'var(--text-muted)' }}>{v.status}</td>
                    <td style={{ ...td, fontFamily: 'var(--mono)', fontSize: '12px' }}>{usedByText(v)}</td>
                    <td style={{ ...td, whiteSpace: 'nowrap' }}>
                      <button style={smallButton} onClick={() => startEdit(v)} disabled={editing !== null}>Edit</button>{' '}
                      <button style={smallButton} onClick={() => remove(v)}>Remove</button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Sub>
    </div>
  );
}
