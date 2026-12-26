import { StrictMode, useCallback, useEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { type Metrics, type Role, type Session, get, message, money, post } from './api'
import { Approvals } from './Approvals'
import './index.css'
import { Ledger } from './Ledger'
import { Replay } from './Replay'
import { ScenarioLab } from './ScenarioLab'
import { Problem } from './ui'

const TABS = [['scenarios', 'Scenarios'], ['approvals', 'Approvals'], ['ledger', 'Audit ledger'], ['replay', 'Replay']] as const
const current = () => TABS.find(([id]) => `#${id}` === location.hash)?.[0] ?? 'scenarios'

function App() {
  const [session, setSession] = useState<Session | null>(null)
  const [metrics, setMetrics] = useState<Metrics | null>(null)
  const [tab, setTab] = useState(current)
  const [error, setError] = useState('')
  const [resetting, setResetting] = useState(false)
  const started = useRef(false)
  const refresh = useCallback(() => get<Metrics>('/metrics').then(setMetrics).catch(e => setError(message(e))), [])
  const open = useCallback(async (path: string, body?: unknown) => {
    try { setError(''); setSession(await post<Session>(path, body)); refresh() } catch (e) { setError(message(e)) }
  }, [refresh])
  const reset = async () => { setResetting(true); setMetrics(null); await open('/session/reset'); setResetting(false) }
  const setRole = (role: Role) => open('/session/role', { role })
  useEffect(() => {
    if (!started.current) { started.current = true; open('/session') }
    const move = () => { setTab(current()); scrollTo(0, 0) }
    addEventListener('hashchange', move)
    return () => removeEventListener('hashchange', move)
  }, [open])
  return (
    <>
      <header className="bg-navy text-white">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center gap-x-8 gap-y-3 px-5 py-3">
          <a href="#scenarios" className="text-lg font-bold tracking-tight">TraceKernel</a>
          <nav aria-label="Main" className="flex flex-wrap gap-x-6 gap-y-1">
            {TABS.map(([id, name]) => (
              <a key={id} href={`#${id}`} aria-current={tab === id ? 'page' : undefined}
                className={`border-b-2 py-1 text-sm ${tab === id ? 'border-teal-soft font-semibold' : 'border-transparent text-white/75 hover:text-white'}`}>
                {name}{id === 'approvals' && metrics && metrics.waiting > 0 && ` (${metrics.waiting})`}</a>
            ))}
          </nav>
          {session && (
            <div className="ml-auto flex items-center gap-3 text-sm">
              <label>Role{' '}
                <select className="rounded-sm border border-white/30 bg-navy px-2 py-1" value={session.role} disabled={resetting} onChange={e => setRole(e.target.value as Role)}>
                  <option value="operator">Operator</option><option value="approver">Approver</option><option value="auditor">Auditor</option></select></label>
              <button className="rounded-sm border border-white/30 px-3 py-1 hover:border-white" disabled={resetting} onClick={reset}>Reset sandbox</button>
            </div>
          )}
        </div>
      </header>
      {metrics && (
        <dl className="border-b border-rule bg-white"><div className="mx-auto flex max-w-7xl flex-wrap gap-x-9 gap-y-2 px-5 py-3 text-sm">
          {metrics.accounts.map(a => <div key={a.id}><dt className="text-quiet">{a.name}</dt><dd className="font-semibold">{money(a.balance_minor, a.currency)}</dd></div>)}
          <div className="lg:ml-auto"><dt className="text-quiet">Decisions</dt><dd className="font-semibold">{metrics.executed} paid, {metrics.blocked} blocked, {metrics.waiting} waiting</dd></div>
          <div><dt className="text-quiet">Typical decision time</dt><dd className="font-semibold">{metrics.gateway_ms.p50 === null ? 'No data yet' : `${metrics.gateway_ms.p50.toFixed(1)} ms`}</dd></div>
        </div></dl>
      )}
      {error && <div className="mx-auto max-w-7xl px-5"><Problem>{error}</Problem></div>}
      {(resetting || (!session && !error)) && <p className="px-5 py-16 text-center text-quiet">Preparing your private sandbox</p>}
      {session && !resetting && tab === 'scenarios' && <ScenarioLab session={session} refresh={refresh} setRole={setRole} />}
      {session && !resetting && tab === 'approvals' && <Approvals session={session} refresh={refresh} setRole={setRole} />}
      {session && !resetting && tab === 'ledger' && <Ledger session={session} />}
      {session && !resetting && tab === 'replay' && <Replay session={session} />}
      <footer className="mx-auto max-w-7xl px-5 py-8 text-sm text-quiet">All companies, accounts, invoices and FX rates are simulated. The rules, locking, hashing, signatures and replay are real.</footer>
    </>
  )
}
createRoot(document.getElementById('root')!).render(<StrictMode><App /></StrictMode>)
