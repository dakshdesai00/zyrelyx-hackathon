import { useCallback, useEffect, useState } from 'react'
import { type AuditRow, type Session, type Verification, get, message, money, post } from './api'
import { Empty, Outcome, Page, Problem, Raw } from './ui'

type Full = Verification & { replayed: number; replay_mismatches: unknown[]; head: string }
type Tamper = { attack: string; with_checkpoints: Verification; hash_chain_only: Verification }
const ATTACKS: [string, string][] = [['edit', 'Change an amount'], ['delete', 'Delete a record'], ['truncate', 'Drop the latest record'], ['rewrite', 'Rewrite the whole chain']]
const KIND: Record<string, string> = { GENESIS: 'Sandbox opened', DECISION: 'Decision', POLICY_ACTIVATED: 'Policy changed', APPROVAL_REJECTED: 'Person rejected the payment' }

const Check = ({ title, result }: { title: string; result: Verification }) => (
  <div><dt className="text-sm text-quiet">{title}</dt>
    <dd className={`mt-0.5 font-semibold ${result.valid ? 'text-hold' : 'text-teal'}`}>{result.valid ? 'Missed it' : 'Caught it'}</dd>
    {result.problems[0] && <dd className="text-sm">Record {result.problems[0].seq}: {result.problems[0].issue}</dd>}</div>
)

export function Ledger({ session }: { session: Session }) {
  const [rows, setRows] = useState<AuditRow[]>([])
  const [check, setCheck] = useState<Full | null>(null)
  const [tamper, setTamper] = useState<Tamper | null>(null)
  const [error, setError] = useState('')
  const guard = useCallback(async (work: () => Promise<void>) => { setError(''); try { await work() } catch (e) { setError(message(e)) } }, [])
  const verify = useCallback(() => guard(async () => setCheck(await get<Full>('/audit/verify'))), [guard])
  useEffect(() => { setTamper(null); guard(async () => setRows(await get('/audit'))); verify() }, [guard, verify, session.sandbox])
  const healthy = check?.valid && !check.replay_mismatches.length
  return (
    <Page title="Audit ledger" intro="Every decision is a record that includes the fingerprint of the one before it. Changing any record breaks the links after it, and signed checkpoints catch a chain that was cut short or rebuilt."
      action={<div className="flex gap-2"><a className="btn-quiet" href="/api/audit/export" download>Download ledger</a><button className="btn" onClick={verify}>Verify now</button></div>}>
      {error && <Problem>{error}</Problem>}
      {check && (
        <p role="status" className={`border-l-4 bg-mist px-5 py-4 ${healthy ? 'border-teal' : 'border-stop'}`}>
          <span className="font-semibold">{healthy ? 'The ledger is intact.' : 'The ledger has problems.'}</span>{' '}
          {check.records} records and {check.checkpoints} signed {check.checkpoints === 1 ? 'checkpoint' : 'checkpoints'} verified. {check.replayed} decisions recalculated from the start, {check.replay_mismatches.length} differences.
        </p>
      )}
      <section className="mt-8">
        <h2 className="text-xl font-bold text-navy">Try to tamper with it</h2>
        <p className="mt-1 max-w-[68ch] text-sm text-quiet">Each attack runs on a copy, then the real verifier checks that copy. Your ledger stays unchanged.</p>
        <div className="mt-3 flex flex-wrap gap-2">
          {ATTACKS.map(([id, name]) => <button key={id} className="btn-quiet" onClick={() => guard(async () => setTamper(await post('/audit/tamper-demo', { attack: id })))}>{name}</button>)}
        </div>
        {tamper && <dl aria-live="polite" className="mt-4 grid gap-5 border border-rule p-5 sm:grid-cols-2">
          <p className="font-semibold sm:col-span-2">{ATTACKS.find(a => a[0] === tamper.attack)?.[1]}</p>
          <Check title="Hash links alone" result={tamper.hash_chain_only} /><Check title="Hash links and signed checkpoints" result={tamper.with_checkpoints} /></dl>}
      </section>
      <section className="mt-10">
        <h2 className="mb-3 text-xl font-bold text-navy">Records</h2>
        {rows.length <= 1 && <Empty>Only the opening record exists. <a className="font-semibold text-teal underline" href="#scenarios">Run a scenario</a> to add decisions.</Empty>}
        <ol className="border-l-2 border-navy">
          {[...rows].reverse().map(r => {
            const d = r.body.payload
            return (
              <li key={r.seq} className="relative pb-5 pl-6">
                <span aria-hidden className="absolute top-1.5 -left-[7px] size-3 bg-navy" />
                <p><span className="font-semibold">Record {r.seq}</span> <span className="text-quiet">{KIND[r.body.kind] ?? r.body.kind}, {r.body.at.slice(0, 19).replace('T', ' ')} UTC</span></p>
                {d.evaluation && <p className="text-sm"><Outcome value={d.evaluation.decision} /> {money(d.proposal.amount_minor, d.proposal.currency)}, {d.proposal.purpose}
                  {d.evaluation.violations.length > 0 && `, stopped by ${d.evaluation.violations.join(', ')}`}{d.approval && `, approved by ${d.approval.approver}`}</p>}
                <p className="hash mt-1 text-quiet">{r.prev_hash.slice(0, 16)} then {r.curr_hash.slice(0, 16)}</p>
                <details className="text-sm"><summary className="cursor-pointer text-quiet">Full record</summary><Raw value={r} /></details>
              </li>
            )
          })}
        </ol>
      </section>
    </Page>
  )
}
