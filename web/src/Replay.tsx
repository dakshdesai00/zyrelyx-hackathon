import { useEffect, useState } from 'react'
import { type Policy, type SequenceResult, type Session, get, label, message, money, post } from './api'
import { Empty, Outcome, Page, Problem } from './ui'

type Key = 'corridor' | 'review' | 'party' | 'single'
const FIELDS: [Key, string][] = [['corridor', 'Daily USD to EUR limit'], ['review', 'Person must review above'], ['party', 'Daily limit per vendor'], ['single', 'Limit per payment']]
const PRESETS: [string, Partial<Record<Key, number>>][] = [
  ['Lower the daily limit to $55,000', { corridor: 55_000 }], ['Review everything above $24,000', { review: 24_000 }], ['Raise the daily limit to $150,000', { corridor: 150_000 }],
]
const LANE = 'USD>EUR'
const read = (p: Policy): Record<Key, number> => ({ corridor: p.corridor_daily_usd_minor[LANE] / 100, review: p.review_threshold_usd_minor / 100, party: p.counterparty_daily_usd_minor / 100, single: p.per_transaction_usd_minor / 100 })
const NAMES: Record<string, string> = { [`corridor_daily_usd_minor.${LANE}`]: FIELDS[0][1], review_threshold_usd_minor: FIELDS[1][1], counterparty_daily_usd_minor: FIELDS[2][1], per_transaction_usd_minor: FIELDS[3][1] }

/** The API returns stored policies with string amounts and accepts integers. */
const numeric = (value: any): any => typeof value === 'object' && value ? Object.fromEntries(Object.entries(value).map(([k, v]) => [k, k === 'name' ? v : numeric(v)])) : Number(value)

export function Replay({ session }: { session: Session }) {
  const [base, setBase] = useState<Policy | null>(null)
  const [form, setForm] = useState<Record<Key, number> | null>(null)
  const [result, setResult] = useState<SequenceResult | null>(null)
  const [error, setError] = useState('')
  useEffect(() => {
    setResult(null)
    get<{ body: unknown }>('/policy').then(p => { const body = numeric(p.body) as Policy; setBase(body); setForm(read(body)) }).catch(e => setError(message(e)))
  }, [session.sandbox])
  async function replay(values: Record<Key, number>) {
    if (!base) return
    setForm(values); setError('')
    const cents = (n: number) => Math.round(n * 100)
    try {
      setResult(await post('/replay/sequence', { policy: {
        ...base, name: 'What if', corridor_daily_usd_minor: { ...base.corridor_daily_usd_minor, [LANE]: cents(values.corridor) },
        review_threshold_usd_minor: cents(values.review), counterparty_daily_usd_minor: cents(values.party), per_transaction_usd_minor: cents(values.single) } }))
    } catch (e) { setResult(null); setError(message(e)) }
  }
  const diffs = result?.policy_diff.filter(d => d.field !== 'name') ?? []
  return (
    <Page title="What if the rules had been different?" intro="Change a limit and replay every past decision under it, in order. When an earlier payment changes, later ones see the new balances and totals. Nothing is saved and no money moves.">
      <div className="grid gap-10 lg:grid-cols-[19rem_minmax(0,1fr)]">
        <form onSubmit={e => { e.preventDefault(); if (form) replay(form) }}>
          <h2 className="font-bold text-navy">Try a change</h2>
          <div className="mt-2 flex flex-col gap-2">{PRESETS.map(([name, change]) => <button type="button" key={name} disabled={!base} className="btn-quiet text-left" onClick={() => base && replay({ ...read(base), ...change })}>{name}</button>)}</div>
          <h2 className="mt-7 font-bold text-navy">Or set your own</h2>
          {form && FIELDS.map(([key, name]) => (
            <label key={key} className="mt-3 block text-sm">{name}, in US dollars
              <input className="field mt-1" type="number" min={1} step="0.01" required value={Number.isNaN(form[key]) ? '' : form[key]} onChange={e => setForm({ ...form, [key]: e.target.valueAsNumber })} /></label>
          ))}
          <button className="btn mt-4 w-full" disabled={!form}>Replay history</button>
        </form>
        <section aria-live="polite">
          {error && <Problem>{error}</Problem>}
          {!result && !error && <Empty>Pick a change to see which past decisions it would alter.</Empty>}
          {result && !result.decisions.length && <Empty>There are no decisions yet. <a className="font-semibold text-teal underline" href="#scenarios">Run a scenario</a> first.</Empty>}
          {result && result.decisions.length > 0 && (
            <>
              <h2 className="text-2xl font-bold text-navy">{result.changed ? `${result.changed} of ${result.decisions.length} decisions would change` : `All ${result.decisions.length} decisions stay the same`}</h2>
              {result.first_divergence_seq !== null && <p className="mt-1 text-sm text-quiet">History first differs at audit record {result.first_divergence_seq}.</p>}
              <ul className="mt-3 text-sm">{diffs.map(d => <li key={d.field}>{NAMES[d.field] ?? d.field}: <s className="text-quiet">{money(String(d.old))}</s> <strong>{money(String(d.new))}</strong></li>)}</ul>
              <div className="mt-5 overflow-x-auto"><table className="w-full min-w-[38rem] text-left text-sm">
                <thead className="border-b-2 border-navy"><tr><th className="py-2 pr-4">Payment</th><th className="py-2 pr-4">What happened</th><th className="py-2 pr-4">What would happen</th><th className="py-2">Why</th></tr></thead>
                <tbody>{result.decisions.map(d => (
                  <tr key={d.proposal_id} className={`border-b border-rule align-top ${d.changed ? 'bg-mist' : ''}`}>
                    <td className="py-3 pr-4 pl-2">{money(d.proposal.amount_minor, d.proposal.currency)} to {label(d.proposal.beneficiary_id ?? d.proposal.destination_account_id ?? '')}<span className="block text-xs text-quiet">Record {d.seq}</span></td>
                    <td className="py-3 pr-4"><Outcome value={d.original} /></td><td className="py-3 pr-4"><Outcome value={d.replayed} /></td>
                    <td className="py-3">{(d.violations ?? []).join(', ') || 'Passes every rule'}{d.cascaded && <span className="block text-xs text-quiet">Affected by an earlier change</span>}</td>
                  </tr>))}</tbody></table></div>
              <h3 className="mt-7 font-bold text-navy">Balances at the end</h3>
              <dl className="mt-2 flex flex-wrap gap-x-10 gap-y-3 text-sm">{Object.entries(result.final_balances).map(([id, v]) => <div key={id}><dt className="text-quiet">{label(id)}</dt><dd className="font-semibold">{money(v, id.slice(-3).toUpperCase())}</dd></div>)}</dl>
            </>
          )}
        </section>
      </div>
    </Page>
  )
}
