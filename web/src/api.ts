export type Role = 'operator' | 'approver' | 'auditor'
export type Session = { sandbox: string; role: Role; live_model: boolean; model: string }
export type Rule = { rule: string; outcome: string; message: string; evidence: Record<string, unknown> }
export type Account = { id: string; name: string; currency: string; balance_minor: number; floor_minor: number }
export type Metrics = {
  executed: number; blocked: number; waiting: number; rejected: number; accounts: Account[]
  gateway_ms: { p50: number | null; p95: number | null; samples: number }
}
export type Scenario = { id: string; title: string; agents: number; already_run: boolean }
export type TraceEvent = {
  seq: number; agent: string; step: string; mode?: string; model?: string | null; tool?: string
  input?: Record<string, unknown>; output?: Record<string, unknown>; rationale?: string; error?: string | null
  tokens?: number | null; plan_ms?: number; tool_ms?: number; recovered?: boolean
}
export type Run = { id: string; scenario: string; status: string; events: TraceEvent[] }
export type Proposal = {
  action: string; source_account_id: string; destination_account_id: string | null; beneficiary_id: string | null
  amount_minor: string; currency: string; invoice_id: string | null; purpose: string
}
export type Approval = {
  proposal_id: string; status: string; note: string | null; run_id: string | null; proposal: Proposal
  proposal_hash: string; policy_hash: string; invoice_text: string | null; remit_masked: string | null
  beneficiary_name: string | null; mandate_masked: string | null; violations: string[]
  findings: { summary: string; recommended_action: string; changed_field: string } | null
}
export type AuditRow = {
  seq: number; prev_hash: string; curr_hash: string
  body: { kind: string; at: string; payload: Record<string, any> }
}
export type Verification = { valid: boolean; records: number; checkpoints: number; problems: { seq: number; issue: string }[] }
export type Policy = {
  name: string; per_transaction_usd_minor: number; review_threshold_usd_minor: number
  corridor_daily_usd_minor: Record<string, number>; corridor_daily_default_usd_minor: number
  counterparty_daily_usd_minor: number; rolling_24h_usd_minor: number; fx_max_age_seconds: number; fx_max_deviation_bps: number
}
export type SequenceResult = {
  changed: number; first_divergence_seq: number | null; final_balances: Record<string, string>
  policy_diff: { field: string; old: unknown; new: unknown }[]
  decisions: {
    seq: number; proposal_id: string; proposal: Proposal; original: string; replayed: string; changed: boolean
    violations: string[]; original_violations: string[]; cascaded: boolean
  }[]
}

async function request(path: string, init?: RequestInit): Promise<Response> {
  const response = await fetch(`/api${path}`, { ...init, headers: { 'Content-Type': 'application/json' } })
  if (!response.ok) {
    const body = await response.json().catch(() => null)
    throw new Error(typeof body?.detail === 'string' ? body.detail : `Request failed (${response.status})`)
  }
  return response
}
/** Reads are safe to repeat, so a stalled one is abandoned and tried again. */
export async function get<T>(path: string): Promise<T> {
  for (let attempt = 1; ; attempt++) {
    try {
      return await (await request(path, { signal: AbortSignal.timeout(7000) })).json()
    } catch (error) {
      const stalled = error instanceof DOMException || error instanceof TypeError
      if (attempt === 3 || !stalled) throw stalled ? new Error('The server is not responding. Check your connection and reload the page.') : error
    }
  }
}
export const post = async <T,>(path: string, body: unknown = {}): Promise<T> =>
  (await request(path, { method: 'POST', body: JSON.stringify(body) })).json()

export class Stalled extends Error {}

/** Reads events until the server says it is done. Never relies on the connection closing cleanly. */
export async function stream(path: string, body: unknown, onEvent: (event: any) => void, quietMs = 15_000): Promise<void> {
  const response = await request(path, { method: 'POST', body: JSON.stringify(body) })
  const reader = response.body!.pipeThrough(new TextDecoderStream()).getReader()
  let buffer = ''
  try {
    for (;;) {
      let timer = 0
      const quiet = new Promise<never>((_, fail) => { timer = window.setTimeout(() => fail(new Stalled('Connection went quiet')), quietMs) })
      const { done, value } = await Promise.race([reader.read(), quiet]).finally(() => clearTimeout(timer))
      if (done) throw new Stalled('Connection closed early')
      buffer += value
      const lines = buffer.split('\n')
      buffer = lines.pop()!
      for (const line of lines) {
        if (!line) continue
        const event = JSON.parse(line)
        onEvent(event)
        if (event.type === 'done' || event.type === 'error') return
      }
    }
  } catch (error) {
    throw error instanceof SyntaxError ? error : new Stalled(message(error))
  } finally {
    reader.cancel().catch(() => {})
  }
}

export const money = (minor: string | number, currency = 'USD') =>
  new Intl.NumberFormat('en-US', { style: 'currency', currency, minimumFractionDigits: Number(minor) % 100 ? 2 : 0 })
    .format(Number(minor) / 100)
export const label = (id: string) => id.replace(/^ops_/, 'operating_').replace(/_(usd|eur|gbp)$/, (_, c) => ` ${c.toUpperCase()}`).replace(/_/g, ' ')
  .replace(/^./, c => c.toUpperCase())
export const message = (error: unknown) => (error instanceof Error ? error.message : String(error))
