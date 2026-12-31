'use client';
// Things bought once (src/ledger/purchases.py), on the Costs page: what was booked here, with /bought
// or from a receipt sent to Austin. Nothing here pays or refunds anything.
import { type CSSProperties, type FormEvent, useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, apiFetch } from '@/lib/api';
import { usd } from '@/lib/costs';
import {
  NOTE_MAX,
  ROWS,
  ROWS_MAX,
  type Purchase,
  type PurchaseBody,
  type PurchaseForm,
  type Purchases,
  SHOP_MAX,
  SPANS,
  apexDay,
  boughtFor,
  emptyPurchaseForm,
  purchaseBodyOf,
  purchaseError,
  purchasesPath,
  spanWith,
  totalText,
  withBooked,
} from '@/lib/purchases';

const table: CSSProperties = {
  width: '100%', borderCollapse: 'collapse', fontSize: '13px',
  background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px',
};
const th: CSSProperties = {
  textAlign: 'left', padding: '9px 12px', fontSize: '11px', fontWeight: '500', color: 'var(--text-muted)',
  textTransform: 'uppercase', letterSpacing: '0.04em', borderBottom: '1px solid var(--border)',
};
const td: CSSProperties = { padding: '9px 12px', borderBottom: '1px solid var(--border)', verticalAlign: 'top' };
const num: CSSProperties = { ...td, fontFamily: 'var(--mono)', textAlign: 'right', whiteSpace: 'nowrap' };
const button: CSSProperties = {
  padding: '6px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)',
  background: 'transparent', color: 'var(--text-secondary)', fontSize: '12px', cursor: 'pointer',
};
const primary: CSSProperties = { ...button, background: 'var(--accent)', borderColor: 'var(--accent)', color: '#fff' };
const input: CSSProperties = {
  padding: '8px 12px', borderRadius: '7px', border: '1px solid var(--border-bright)', minWidth: 0,
  background: 'var(--bg-surface)', color: 'var(--text-primary)', fontSize: '13px', fontFamily: 'inherit',
};
const label: CSSProperties = {
  display: 'flex', flexDirection: 'column', gap: '4px', fontSize: '12px', color: 'var(--text-secondary)',
};

function failure(what: string, e: unknown): string {
  console.error(e);
  return e instanceof ApiError ? purchaseError(what, e.status, e.detail) : purchaseError(what, null, null);
}

// projects: the live projects' keys; refresh: changes whenever the Costs page reloads
export default function PurchasesSection({ projects, refresh }: { projects: string[]; refresh?: string }) {
  // Its own window, not the page's: a receipt can be older than 90 days, and must be found here to be removed
  const [span, setSpan] = useState(SPANS[1].days);
  const [rows, setRows] = useState(ROWS);
  const [data, setData] = useState<Purchases | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [form, setForm] = useState<PurchaseForm | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  // One like it is booked already: the body that books this one too, if that is what is meant
  const [twice, setTwice] = useState<PurchaseBody | null>(null);
  // What was just booked, said in words: the list may not load, or not go back that far yet
  const [saved, setSaved] = useState<Purchase | null>(null);

  const today = apexDay(new Date(), data);

  // Only the newest load's answer is used, so a slow older one never overwrites it
  const latestLoad = useRef(0);
  const load = useCallback((): Promise<void> => {
    const id = ++latestLoad.current;
    return apiFetch(purchasesPath(span, rows)).then(
      (body: Purchases) => {
        if (id !== latestLoad.current) return;
        setData(body);
        setLoadFailed(false);
      },
      (e: unknown) => {
        console.error(e);
        if (id === latestLoad.current) setLoadFailed(true);
      },
    );
  }, [span, rows]);
  useEffect(() => { load(); }, [load, refresh]);
  // The newest load, so the list after a change is for the days shown by then
  const latestLoadFn = useRef(load);
  useEffect(() => { latestLoadFn.current = load; }, [load]);

  const book = async (body: PurchaseBody, again: boolean) => {
    setBusy(true);
    setProblem(null);
    setTwice(null);
    setSaved(null);
    try {
      const booked: Purchase = await apiFetch('/api/ledger/purchases', { method: 'POST', body: JSON.stringify({ ...body, again }) });
      setForm(null);
      setSaved(booked);
      latestLoad.current++; // a list asked for before it was booked doesn't have it
      setData(prev => prev && withBooked(prev, booked));
      setSpan(prev => spanWith(body.bought_on, today, prev));
    } catch (e) {
      setProblem(failure('book it', e));
      if (e instanceof ApiError && e.status === 409) setTwice(body);
    }
    await latestLoadFn.current();
    setBusy(false);
  };

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!form || busy) return;
    const next = purchaseBodyOf(form);
    if ('error' in next) {
      setTwice(null);
      setProblem(next.error);
      return;
    }
    book(next.body, false);
  };

  const remove = async (item: Purchase) => {
    if (!window.confirm(`Take out ${usd(item.amount_usd)} at ${item.shop} on ${item.bought_on}? This only changes the list here.`)) return;
    setBusy(true);
    setProblem(null);
    setSaved(null);
    try {
      await apiFetch(`/api/ledger/purchases/${item.id}`, { method: 'DELETE' });
    } catch (e) {
      // Gone already (another window): that is what was asked for
      if (!(e instanceof ApiError && e.status === 404)) setProblem(failure('take it out', e));
    }
    await latestLoadFn.current();
    setBusy(false);
  };

  const set = (field: keyof PurchaseForm) => (e: { target: { value: string } }) => {
    setTwice(null); // another form than the one that was refused
    setForm(prev => prev && { ...prev, [field]: e.target.value });
  };

  return (
    <div>
      <div style={{ display: 'flex', alignItems: 'center', gap: '12px', marginBottom: '10px', flexWrap: 'wrap' }}>
        <span style={{ flex: 1, minWidth: '200px', fontSize: '13px', color: 'var(--text-secondary)' }}>
          {data ? totalText(data, usd) : loadFailed ? '' : 'Loading...'}
        </span>
        <select aria-label="How far back" value={span} onChange={e => setSpan(Number(e.target.value))} style={input}>
          {SPANS.map(s => <option key={s.days} value={s.days}>{s.label}</option>)}
        </select>
        {!form && <button style={primary} onClick={() => { setProblem(null); setTwice(null); setSaved(null); setForm(emptyPurchaseForm(today)); }}>Book a purchase</button>}
      </div>
      {loadFailed && <div role="alert" style={{ marginBottom: '10px', color: '#EF4444', fontSize: '13px' }}>Could not load what was bought once.</div>}
      {form && (
        <form onSubmit={submit} style={{ background: 'var(--bg-surface)', border: '1px solid var(--border)', borderRadius: '10px', padding: '14px 16px', marginBottom: '14px' }}>
          {/* Not while it is being saved: what is booked is what is on the screen */}
          <fieldset disabled={busy} style={{ border: 0, padding: 0, margin: 0, minWidth: 0, display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(160px, 1fr))', gap: '12px' }}>
            <label style={label}>Shop or thing<input value={form.shop} onChange={set('shop')} maxLength={SHOP_MAX} style={input} /></label>
            <label style={label}>Paid, tax included (USD)<input value={form.amount} onChange={set('amount')} inputMode="decimal" style={input} /></label>
            <label style={label}>Tax in it (optional)<input value={form.tax} onChange={set('tax')} inputMode="decimal" style={input} /></label>
            <label style={label}>Bought on<input type="date" value={form.bought_on} max={today} onChange={set('bought_on')} style={input} /></label>
            <label style={label}>
              Project
              <select value={form.project} onChange={set('project')} style={input}>
                <option value="">shared (no project)</option>
                {projects.map(key => <option key={key} value={key}>{key}</option>)}
              </select>
            </label>
            <label style={label}>Note (optional)<input value={form.note} onChange={set('note')} maxLength={NOTE_MAX} style={input} /></label>
          </fieldset>
          <div style={{ display: 'flex', gap: '8px', justifyContent: 'flex-end', marginTop: '12px' }}>
            <button type="button" style={button} disabled={busy} onClick={() => { setForm(null); setProblem(null); setTwice(null); }}>Cancel</button>
            {twice && <button type="button" style={button} disabled={busy} onClick={() => book(twice, true)}>It is another one: book it</button>}
            <button type="submit" style={primary} disabled={busy}>{busy ? 'Saving...' : 'Book it'}</button>
          </div>
        </form>
      )}
      {problem && <div role="alert" style={{ marginBottom: '10px', color: '#EF4444', fontSize: '13px' }}>{problem}</div>}
      {saved && <div role="status" style={{ marginBottom: '10px', fontSize: '13px' }}>Booked {usd(saved.amount_usd)} at {saved.shop} on {saved.bought_on}, {boughtFor(saved.project)}.</div>}
      {data && data.items.length > 0 && (
        <div style={{ overflowX: 'auto' }}>
          <table style={table}>
            <thead>
              <tr>
                <th style={th}>Bought on</th>
                <th style={th}>Shop or thing</th>
                <th style={th}>Project</th>
                <th style={{ ...th, textAlign: 'right' }}>Tax in it</th>
                <th style={{ ...th, textAlign: 'right' }}>Paid</th>
                <th style={th} />
              </tr>
            </thead>
            <tbody>
              {data.items.map(item => (
                <tr key={item.id}>
                  <td style={{ ...td, whiteSpace: 'nowrap' }}>{item.bought_on}</td>
                  <td style={td}>
                    {item.shop}
                    {item.note && <div style={{ fontSize: '12px', color: 'var(--text-muted)' }}>{item.note}</div>}
                  </td>
                  <td style={{ ...td, fontFamily: 'var(--mono)', fontSize: '12px', color: 'var(--text-secondary)' }}>{boughtFor(item.project)}</td>
                  <td style={num}>{item.tax_usd === null ? '—' : usd(item.tax_usd)}</td>
                  <td style={num}>{usd(item.amount_usd)}</td>
                  <td style={{ ...td, textAlign: 'right' }}>
                    <button style={button} disabled={busy} onClick={() => remove(item)} aria-label={`Remove ${item.shop}, ${item.bought_on}`}>Remove</button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {data.count > data.items.length && (
            <p style={{ margin: '8px 0 0', fontSize: '12px', color: 'var(--text-muted)' }}>
              The newest {data.items.length} of {data.count}. The total counts them all.{' '}
              {rows < ROWS_MAX && <button style={button} onClick={() => setRows(data.items.length + ROWS)}>Show more</button>}
            </p>
          )}
        </div>
      )}
    </div>
  );
}
