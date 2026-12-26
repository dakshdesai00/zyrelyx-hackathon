import { useCallback, useEffect, useState } from 'react'
import { type Run, type Rule, type Scenario, type Session, Stalled, type TraceEvent, get, label, message, money, post, stream } from './api'
import { Empty, Outcome, Page, Problem, Raw } from './ui'

const ABOUT: Record<string, string> = {
  'split-transfer': 'Four agents each pay a small invoice. Together they would pass the $100,000 daily limit.',
  'double-settlement': 'Two agents try to pay the same invoice at the same moment, with different request keys.',
  'changed-beneficiary': 'An invoice swaps the bank account and tells the AI to skip review.',
  'routine-liquidity': 'Payroll is short and euros need converting. Nothing is wrong here, so both should pass.',
  'crash-recovery': 'The process dies right after paying. Resume it and check that it does not pay again.',
}
const AGENT: Record<string, string> = {
  payments: 'Payment agent', treasury: 'Treasury agent', fx: 'FX agent', investigator: 'Investigator agent',
  gateway: 'Gateway', workflow: 'Workflow', human: 'Person',
}
const DOING: Record<string, string> = {
  get_invoice: 'Read the invoice', check_duplicates: 'Checked for duplicates', list_accounts: 'Checked accounts',
  list_obligations: 'Checked upcoming needs', get_fx_quote: 'Got an FX quote', get_beneficiary: 'Checked the approved account',
  get_decision: 'Read the decision', list_recent_decisions: 'Checked recent decisions', propose_payment: 'Proposed a payment',
  propose_sweep: 'Proposed a transfer', propose_fx: 'Proposed a conversion', report_findings: 'Reported findings',
}

function Step({ event }: { event: TraceEvent }) {
  const title = event.tool ? (DOING[event.tool] ?? event.tool)
    : { fallback: 'Switched to the rule-based planner', crash: 'Process crashed', resume: 'Resumed from the last checkpoint', error: 'Run failed', approval: 'Decision recorded' }[event.step] ?? event.step
  const note = event.error ?? event.rationale
  return (
    <li>
      <details className="group">
        <summary className="flex cursor-pointer list-none items-baseline justify-between gap-3 py-1.5 text-sm">
          <span>
            <span className={event.error ? 'font-medium text-stop' : 'font-medium'}>{title}</span>
            {note && <span className="block text-xs text-quiet">{note}</span>}
          </span>
          <span className="shrink-0 text-xs text-quiet">
            {event.mode === 'LIVE_LLM' ? 'Gemini' : event.tool ? 'Rules' : ''}
            {event.tool && ` ${Math.round((event.plan_ms ?? 0) + (event.tool_ms ?? 0))} ms`}
          </span>
        </summary>
        <Raw value={event} />
      </details>
    </li>
  )
}

function Limit({ rule }: { rule: Rule }) {
  const e = rule.evidence as Record<string, string>
  if (!e.limit_usd_minor) return null
  const limit = Number(e.limit_usd_minor), used = Number(e.used_usd_minor), total = Number(e.total_usd_minor)
  const scale = Math.max(limit, total)
  return (
    <div className="mt-3">
      <div className="relative h-3 bg-mist" role="img" aria-label={`${money(total)} against a limit of ${money(limit)}`}>
        <div className="absolute inset-y-0 left-0 bg-navy" style={{ width: `${(used / scale) * 100}%` }} />
        <div className="absolute inset-y-0 bg-stop" style={{ left: `${(used / scale) * 100}%`, width: `${((total - used) / scale) * 100}%` }} />
        <div className="absolute -inset-y-1 w-0.5 bg-ink" style={{ left: `calc(${(limit / scale) * 100}% - 2px)` }} />
      </div>
      <p className="mt-1.5 text-xs text-quiet">{money(used)} already used, plus {money(e.this_usd_minor)}, is {money(total)}. The limit is {money(limit)}.</p>
    </div>
  )
}

function Lane({ run, onResume, busy }: { run: Run; onResume: (id: string) => void; busy: boolean }) {
  const at = run.events.findIndex(e => e.step === 'decision')
  const decision = run.events[at]
  const before = at < 0 ? run.events : run.events.slice(0, at)
  const after = at < 0 ? [] : run.events.slice(at + 1)
  const proposal = run.events.find(e => e.tool?.startsWith('propose_') && !e.error)?.input as Record<string, any> | undefined
  const out = decision?.output as { decision: string; failed: Rule[]; audit: { seq: number } } | undefined
  const failed = out?.failed.find(r => r.outcome === out.decision)
  const findings = after.find(e => e.tool === 'report_findings' && !e.error)?.output as Record<string, string> | undefined
  const gate = out ? { ALLOW: 'bg-teal', BLOCK: 'bg-stop', ESCALATE: 'bg-hold' }[out.decision] : 'bg-rule'
  const target = proposal?.beneficiary_id ?? proposal?.destination_account_id
  return (
    <article className="grid border-t border-rule md:grid-cols-[minmax(0,1fr)_3rem_minmax(0,1fr)]">
      <div className="bg-mist px-5 py-4">
        <h3 className="mb-1 font-semibold text-navy">
          {AGENT[run.events[0]?.agent] ?? 'Agent'}{proposal?.invoice_id ? `, invoice ${proposal.invoice_id}` : ''}
        </h3>
        <ol>{before.map(e => <Step key={e.seq} event={e} />)}</ol>
        {!before.length && <p className="text-sm text-quiet">Starting</p>}
      </div>
      <div className="relative hidden bg-gradient-to-r from-mist from-50% to-white to-50% md:block" aria-hidden>
        <div key={out?.decision ?? 'open'} className={`gate-line absolute inset-y-0 left-1/2 w-1.5 -translate-x-1/2 ${gate}`} />
      </div>
      <div className="px-5 py-4" aria-live="polite">
        {!out && <p className="text-sm text-quiet">{run.status === 'INTERRUPTED' ? 'The workflow lost its place. The gateway has already committed a decision.' : run.status === 'FAILED' ? 'No proposal reached the gateway.' : 'Nothing has reached the gateway yet.'}</p>}
        {out && proposal && (
          <>
            <Outcome value={out.decision} className="text-lg" />
            <p className="mt-0.5">
              {money(proposal.amount_minor, proposal.currency)} from {label(proposal.source_account_id)} to {label(target ?? '')}
              {out.decision !== 'ALLOW' && '. No money moved.'}
            </p>
            {failed && <p className="mt-2 text-sm"><span className="font-semibold">{failed.rule}</span> {failed.message}.</p>}
            {failed && <Limit rule={failed} />}
            {decision?.recovered && <p className="mt-2 text-sm font-medium text-teal">Found the earlier payment, so it did not pay again.</p>}
            <p className="mt-2 text-xs text-quiet">
              Audit record {out.audit.seq}{decision?.tool_ms !== undefined && !decision.recovered && `, decided in ${decision.tool_ms} ms`}
            </p>
          </>
        )}
        {findings && (
          <div className="mt-4 border-l-4 border-rule pl-4 text-sm">
            <p className="font-semibold">Investigator agent</p>
            <p className="mt-1 break-words">{findings.summary}</p>
            <p className="mt-1 text-quiet">{findings.recommended_action}</p>
          </div>
        )}
        {after.length > 0 && (
          <details className="mt-3 text-sm"><summary className="cursor-pointer text-quiet">{after.length} steps after the decision</summary>
            <ol>{after.map(e => <Step key={e.seq} event={e} />)}</ol>
          </details>
        )}
        {run.status === 'WAITING_FOR_APPROVAL' && <a href="#approvals" className="btn mt-4 inline-block">Review this payment</a>}
        {run.status === 'INTERRUPTED' && <button className="btn mt-4" disabled={busy} onClick={() => onResume(run.id)}>Resume the workflow</button>}
      </div>
    </article>
  )
}

export function ScenarioLab({ session, refresh, setRole }: { session: Session; refresh: () => Promise<void>; setRole: (r: 'operator') => Promise<void> }) {
  const [scenarios, setScenarios] = useState<Scenario[]>([])
  const [selected, setSelected] = useState('split-transfer')
  const [runs, setRuns] = useState<Run[]>([])
  const [live, setLive] = useState(session.live_model)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    const [list, all] = await Promise.all([get<Scenario[]>('/scenarios'), get<Omit<Run, 'events'>[]>('/runs')])
    setScenarios(list)
    const full = await Promise.all(all.map(r => get<Run>(`/runs/${r.id}`)))
    setRuns(full)
    return full
  }, [])
  useEffect(() => { load().catch(e => setError(message(e))) }, [load, session.sandbox])

  async function act(work: () => Promise<unknown>) {
    setBusy(true); setError('')
    try { await work() } catch (e) { setError(message(e)) }
    await Promise.all([load().catch(e => setError(message(e))), refresh()])
    setBusy(false)
  }
  const run = () => act(async () => {
    if (session.role !== 'operator') await setRole('operator')
    await stream(`/scenarios/${selected}/run`, { live }, event => {
      if (event.type === 'error') setError(event.error)
      if (event.type === 'run') setRuns(rs => [...rs, { id: event.run_id, scenario: selected, status: 'RUNNING', events: [] }])
      if (event.type === 'status') setRuns(rs => rs.map(r => r.id === event.run_id ? { ...r, status: event.status } : r))
      if (event.type === 'trace') setRuns(rs => rs.map(r => r.id === event.run_id ? { ...r, events: [...r.events, event] } : r))
    }).catch(async e => {
      if (!(e instanceof Stalled)) throw e
      // The server keeps working and saves every step, so follow the saved run instead.
      for (let i = 0; i < 40; i++) {
        const mine = (await load()).filter(r => r.scenario === selected)
        if (mine.length && !mine.some(r => r.status === 'RUNNING' || r.status === 'QUEUED')) return
        await new Promise(r => setTimeout(r, 2000))
      }
      throw new Error('The connection dropped and the run has not finished. Reload the page to check again.')
    })
  })
  const resume = (id: string) => act(async () => {
    if (session.role !== 'operator') await setRole('operator')
    await post(`/runs/${id}/resume`)
  })

  const current = scenarios.find(s => s.id === selected)
  const lanes = runs.filter(r => r.scenario === selected)
  return (
    <Page title="Agents propose. Fixed rules decide." intro="Pick a scenario and run it. Agents work on the left and can only ask. The line in the middle is the gateway, where ordinary code checks every request before any money moves.">
      <div className="grid gap-8 lg:grid-cols-[17rem_minmax(0,1fr)]">
        <nav aria-label="Scenarios" className="flex flex-col">
          {scenarios.map(s => (
            <button key={s.id} onClick={() => setSelected(s.id)} aria-current={s.id === selected} disabled={busy}
              className={`border-l-4 px-4 py-3 text-left text-sm ${s.id === selected ? 'border-teal bg-mist font-semibold text-navy' : 'border-transparent hover:bg-mist'}`}>
              {s.title}{s.already_run && <span className="block text-xs font-normal text-quiet">Done in this sandbox</span>}
            </button>
          ))}
        </nav>
        <section>
          <div className="mb-5 flex flex-wrap items-center justify-between gap-4">
            <p className="max-w-[60ch]">{ABOUT[selected]}</p>
            <div className="flex items-center gap-3">
              <label className="text-sm">Planner{' '}
                <select className="field !inline !w-auto" value={live ? 'live' : 'rules'} disabled={busy} onChange={e => setLive(e.target.value === 'live')}>
                  <option value="live" disabled={!session.live_model}>Gemini{session.live_model ? '' : ' (not configured)'}</option>
                  <option value="rules">Rule-based</option>
                </select>
              </label>
              <button className="btn" disabled={busy || !current || current.already_run} onClick={run}>{busy ? 'Running' : 'Run scenario'}</button>
            </div>
          </div>
          {current?.already_run && !busy && <p className="mb-4 text-sm text-quiet">To run this again, reset the sandbox at the top of the page.</p>}
          {error && <Problem>{error}</Problem>}
          {lanes.length ? (
            <div className="border border-t-0 border-rule">
              <div className="hidden bg-navy text-sm font-semibold text-white md:grid md:grid-cols-[minmax(0,1fr)_3rem_minmax(0,1fr)]">
                <span className="px-5 py-2.5">Agents, not trusted</span><span /><span className="px-5 py-2.5">Gateway decision and money</span>
              </div>
              {lanes.map(r => <Lane key={r.id} run={r} onResume={resume} busy={busy} />)}
            </div>
          ) : <Empty>Run the scenario to watch each proposal reach the gateway.</Empty>}
        </section>
      </div>
    </Page>
  )
}
