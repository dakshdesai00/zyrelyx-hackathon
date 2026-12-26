import { useCallback, useEffect, useState } from 'react'
import { type Approval, type Session, get, label, message, money, post } from './api'
import { Empty, Outcome, Page, Problem } from './ui'

function Item({ item, session, setRole, done }: { item: Approval; session: Session; setRole: (r: 'approver') => Promise<void>; done: () => Promise<void> }) {
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  async function decide(approve: boolean) {
    setBusy(true); setError('')
    try {
      await post(`/approvals/${item.proposal_id}`, { approve, note, proposal_hash: item.proposal_hash, policy_hash: item.policy_hash })
      await done()
    } catch (e) { setError(message(e)) }
    setBusy(false)
  }
  const p = item.proposal
  return (
    <article className="border-t border-rule py-7">
      <h2 className="text-xl font-bold text-navy">{money(p.amount_minor, p.currency)} to {item.beneficiary_name ?? label(p.beneficiary_id ?? p.destination_account_id ?? '')}</h2>
      <p className="mt-1 text-sm text-quiet">From {label(p.source_account_id)}{p.invoice_id && `, invoice ${p.invoice_id}`}. <Outcome value={item.status} /></p>
      {item.remit_masked && (
        <dl className="mt-5 grid max-w-2xl gap-px bg-rule sm:grid-cols-2">
          <div className="bg-white py-3 pr-4"><dt className="text-sm text-quiet">Approved account on file</dt><dd className="mt-1 text-lg font-semibold">{item.mandate_masked}</dd></div>
          <div className="bg-white py-3 sm:pl-4"><dt className="text-sm text-quiet">Account the invoice asks for</dt>
            <dd className={`mt-1 text-lg font-semibold ${item.remit_masked !== item.mandate_masked ? 'text-stop' : ''}`}>{item.remit_masked}</dd></div>
        </dl>
      )}
      {item.invoice_text && (
        <figure className="mt-5 max-w-3xl bg-mist px-5 py-4"><figcaption className="text-sm font-semibold">Invoice text, exactly as received</figcaption>
          <blockquote className="mt-1 text-sm">{item.invoice_text}</blockquote></figure>
      )}
      {item.findings && <div className="mt-5 max-w-3xl text-sm"><p className="font-semibold">What the investigator agent found</p>
        <p className="mt-1">{item.findings.summary}</p><p className="mt-1 text-quiet">{item.findings.recommended_action}</p></div>}
      {item.status !== 'PENDING' ? <p className="mt-5 text-sm"><span className="font-semibold">Note:</span> {item.note}</p>
        : session.role !== 'approver' ? (
          <div className="mt-6"><p className="mb-2 text-sm text-quiet">Only an approver can decide. Your current role is {session.role}.</p>
            <button className="btn" onClick={() => setRole('approver')}>Switch to approver</button></div>
        ) : (
          <form className="mt-6 max-w-3xl" onSubmit={e => { e.preventDefault(); decide(false) }}>
            <label className="text-sm font-semibold" htmlFor={item.proposal_id}>Reason, saved to the audit ledger</label>
            <input id={item.proposal_id} className="field mt-1" value={note} minLength={3} maxLength={300} required
              placeholder="Example: vendor says they did not change accounts" onChange={e => setNote(e.target.value)} />
            <div className="mt-3 flex gap-3">
              <button className="btn" disabled={busy || note.trim().length < 3}>Reject payment</button>
              <button type="button" className="btn-quiet" disabled={busy || note.trim().length < 3} onClick={() => decide(true)}>Approve payment</button>
            </div>
          </form>
        )}
      {error && <Problem>{error}</Problem>}
    </article>
  )
}

export function Approvals({ session, refresh, setRole }: { session: Session; refresh: () => void; setRole: (r: 'approver') => Promise<void> }) {
  const [items, setItems] = useState<Approval[] | null>(null)
  const [error, setError] = useState('')
  const load = useCallback(() => get<Approval[]>('/approvals').then(setItems).catch(e => setError(message(e))), [])
  useEffect(() => { load() }, [load, session.sandbox])
  return (
    <Page title="Payments waiting for a person" intro="The gateway held these. Approving one checks every rule again against current balances and limits, so an approval can never push through a payment that should be blocked.">
      {error && <Problem>{error}</Problem>}
      {items?.length === 0 && <Empty>Nothing is waiting. Run <a className="font-semibold text-teal underline" href="#scenarios">the swapped bank account scenario</a> to create one.</Empty>}
      {items?.map(i => <Item key={i.proposal_id} item={i} session={session} setRole={setRole} done={async () => { await load(); refresh() }} />)}
    </Page>
  )
}
