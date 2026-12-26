# TraceKernel Architecture

Status: implemented and tested locally, 2026-12-27. Live at https://zyrelyx-hackathon.vercel.app.

AI agents propose financial actions. A deterministic gateway decides, executes, and records them. Every decision can be verified and replayed, including against a policy that did not exist at the time.

Money, bank accounts, invoices and FX quotes are simulated. Policy checks, locking, hashing, signatures, replay and measurements are real.

## 1. Decisions

| Area | Decision |
|---|---|
| Database | PostgreSQL only. Local: Homebrew Postgres. Live: Supabase Free. No SQLite path. |
| Backend | Python 3.13, FastAPI, psycopg 3, Pydantic |
| Agents | LangGraph with a Postgres checkpointer; Gemini `gemini-3.5-flash-lite` |
| Frontend | React, TypeScript, Tailwind; four screens |
| Hosting | Vercel Hobby (`arn1`) and Supabase (`eu-north-1`), both in Stockholm. Fallback host: Render. |
| Concurrency | `READ COMMITTED` with one row lock per sandbox (the chain head) |
| Tenancy | Automatic private sandbox per visitor. Reset creates a new sandbox. |
| Audit | RFC 8785 JSON, SHA-256 chain, Ed25519-signed checkpoints |
| Replay | Pure policy function; single-decision and full-sequence modes |

## 2. System shape

```
Browser (4 screens)
   |  signed session cookie: tenant + role
FastAPI
   |-- Agent runtime (LangGraph) --- Gemini, or labeled deterministic planner
   |        | read-only tools + submit_proposal
   |        v
   |-- Execution gateway --- evaluate(proposal, snapshot, policy, as_of)
   |        | one transaction: decision + ledger + audit
   |        v
   |-- Replay and verification (read-only)
   v
PostgreSQL: financial ledger | audit ledger | runs, traces, checkpoints
```

**Trust boundary.** Agents and gateway ship in one deployment, so the boundary is enforced by code and database permissions, not by the network:

- Agent tools use a database role with no write access to ledger or audit tables.
- The only state-changing tool agents have is `submit_proposal`.
- A test fails the build if the agent package imports ledger or execution code.
- Agents never see full account numbers, only masked values and fingerprints.

A production deployment would run the gateway as a separate service with its own credentials.

## 3. Execution gateway

### 3.1 Proposal

Fields: `idempotency_key`, `run_id`, `agent_id`, `action` (`PAYMENT`, `FX_TRANSFER`, `SWEEP`), `source_account_id`, `destination`, `amount_minor`, `currency`, `invoice_id?`, `quote_id?`, `purpose`.

Money is integer minor units. Unknown fields and floats are rejected. The tenant comes from the session, never from the payload.

### 3.2 Transaction algorithm

One `READ COMMITTED` transaction:

1. Lock the sandbox's audit chain head row.
2. Look up `(tenant_id, idempotency_key)`, which is also a unique constraint.
   - Same key and same payload hash: return the original decision.
   - Same key and different payload hash: return 409.
3. Read `as_of` from `clock_timestamp()` **after** the lock is held. `now()` is the transaction start and could put timestamps out of chain order.
4. Read the active policy and build the snapshot in fresh statements, so it includes everything committed while waiting for the lock.
5. Call the policy function.
6. On `ALLOW`: write balanced journal entries, update balances, add exposure entries, insert the settlement.
7. Append the audit record and advance the chain head.
8. Commit.

`BLOCK` and `ESCALATE` are normal outcomes and also commit, so rejections are always audited. An unexpected error rolls everything back, is reported as an error, and never appears as a decision.

**Why one lock.** Locking existing transfers cannot stop a concurrent insert, so two transfers could each fit under a cap and break it together. An earlier design locked invoices, exposure scopes and accounts separately. Every decision must also append to one ordered hash chain, so those locks added deadlock risk without adding parallelism. Taking the chain head first is simpler and covers everything. Removing the lock makes all three race tests fail.

**Why not `SERIALIZABLE`.** It is correct, but it requires whole-transaction retries, and the shared chain head would make conflicts routine.

**Cost.** Decisions within one tenant are serialized by the chain head. Tenants do not contend with each other. The benchmark reports both cases.

### 3.3 Double settlement

An idempotency key only catches a retry of the *same* request. Two agents paying one invoice will use different keys. Two controls cover that case:

- The sandbox lock makes the second transaction wait, see the settlement, and return `BLOCK` under `INV-001`.
- Unique `(tenant_id, invoice_id)` on settlements is the final backstop if the locking code is ever wrong.

### 3.4 Rules

| Rule | Check | Outcome |
|---|---|---|
| ACC-001 | Accounts exist, are active, and currencies match | BLOCK |
| BAL-001 | Sufficient balance | BLOCK |
| LIQ-001 | Source stays above its liquidity floor | BLOCK |
| AMT-001 | Hard per-transaction limit | BLOCK |
| AMT-002 | Human review threshold | ESCALATE |
| EXP-001 | Daily corridor limit | BLOCK |
| EXP-002 | Daily counterparty limit | BLOCK |
| EXP-003 | Rolling 24-hour limit | BLOCK |
| BEN-001 | Beneficiary is on the allowlist | BLOCK |
| BEN-002 | Proposal destination and invoice remit-to both match the approved mandate | ESCALATE |
| INV-001 | Invoice is not already settled | BLOCK |
| INV-002 | Amount and currency match the invoice | BLOCK |
| FX-001 | Quote is fresh and within the allowed deviation | ESCALATE |
| FX-002 | Quote exists and matches the currency pair | BLOCK |

- Every rule is evaluated, with no early exit, so evidence is complete. Precedence is `BLOCK`, then `ESCALATE`, then `ALLOW`.
- Policies are typed JSON documents. Versions are immutable and identified by hash.
- Limits use USD equivalents at the rate stored in the snapshot. Days are UTC. A corridor is source currency to destination currency.
- Same-currency internal sweeps do not consume corridor or counterparty limits. They still face account, balance and liquidity rules.

### 3.5 Human approval

- An approval is bound to the proposal hash and policy version. If either changed since review, the approval is refused.
- Approval re-runs the full transaction against current state. It can satisfy `ESCALATE` rules only and never overrides `BLOCK`.
- Pending escalations move no funds and reserve no exposure.
- Approval requires the Approver role. Agents cannot approve.

## 4. Audit ledger

Separate from the financial ledger. Each record contains the sequence number, kind, proposal, snapshot, policy hash, engine version, rule results, decision, execution receipt, `as_of` and `prev_hash`.

- **Canonical form:** RFC 8785. Money and rates are strings; timestamps are fixed-width UTC with microseconds; text is NFC-normalized at input. The canonicalizer refuses floats.
- **Hash:** `SHA-256("tracekernel:audit:v1\n" || canonical_bytes)`. The exact canonical bytes are stored and verified.
- **Genesis record:** contains the sandbox's opening accounts, mandates, invoices and policy. Policy activations are also chained. FX quotes are external inputs, so replay takes them from the decision record. Nothing outside the chain is needed.
- **Append-only:** the gateway role has `SELECT` and `INSERT` only, and a trigger rejects updates and deletes.
- **Checkpoints:** the chain head and sequence number are signed with Ed25519 after each run. Visitors can download a checkpoint and verify it offline.

**What this proves**

| Attack | Detected by |
|---|---|
| Edited, reordered or removed middle record | Chain verification |
| Deleted latest records | Comparison with a signed checkpoint |
| Whole chain rewritten | A checkpoint downloaded before the rewrite |
| Attacker holds the database and signing key, and nobody kept a checkpoint | **Not detected** |

The claim is "tamper-evident", never "tamper-proof". The tamper demo edits a copy of the chain, not the real one.

## 5. Replay

`evaluate(proposal, snapshot, policy, as_of)` has no database, network, clock or randomness. Live decisions and replay call the same function.

1. **Verify a decision.** Rebuild the snapshot by folding the chain from genesis, compare it with the stored snapshot, then re-evaluate. Replaying the stored snapshot alone would be close to circular.
2. **What-if, single decision.** Same snapshot, new policy. Shows the direct effect of a rule change.
3. **What-if, full sequence.** Re-run the whole history from genesis under the new policy. If an early transfer is now blocked, later ones see different balances and exposure.

Output: original and replayed decision, match status, rules that changed, policy diff, and the first point of divergence. Replay writes nothing to either ledger.

**Limits**
- Replay covers gateway decisions, not LLM output.
- Sequence replay holds agent proposals fixed. Real agents might have acted differently after a different decision.
- Recorded human approvals are reused where the new policy still escalates. New escalations stay pending.

## 6. Agents

| Agent | Tools | Produces |
|---|---|---|
| Treasury Planning | balances, obligations | Sweep proposals |
| FX Execution | seeded quotes, conversion calculator | FX proposals |
| Payment Operations | invoices, duplicate search, mandate status | Payment proposals |
| Exception Investigation | decision, evidence, history (read-only) | Explanation, suggested fix |

```
plan -> submit -> ALLOW -----------------------------------> finish
               \-> BLOCK ----> investigate ----------------> finish
               \-> ESCALATE -> investigate -> wait for human -> finish
```

**Recovery**
- LangGraph re-runs a whole node after a resume. `plan` checkpoints the proposal and its idempotency key before `submit` runs, using `durability="sync"`.
- No node has an automatic retry policy, and `submit` in particular must never get one. On resume it looks up the key first, then submits only if no decision exists.
- A temporary Gemini server error is retried once, because planning has no side effects. After that, or on any other failure, the rule-based planner takes over from the facts already gathered.
- The page follows a run by stream. If the stream goes quiet, it reads the saved run instead.
- Human approval executes through the gateway. The graph then resumes only to record the result.

**LLM use**
- Every step is labeled `LIVE_LLM` or `DETERMINISTIC`. The rule-based planner calls the same tools and gateway.
- Fallback triggers on a missing key, quota error, timeout or spending cap, and the reason is shown in the trace.
- Invalid output gets one repair attempt, then fails visibly.
- Tool calls per run and LLM calls per sandbox and per day are capped.
- Gemini's free tier uses submitted content to improve Google products, so only synthetic data is sent.

**Prompt injection.** Invoice text is untrusted data. The remit-to account is parsed at ingestion, without an LLM, and the gateway compares it with the mandate. `BEN-002` fires whether or not the model was fooled.

**Traces.** Each step stores agent, mode, model, tool, input, output, latency, tokens, retry count and error. Traces show actions and stated rationale, not hidden model reasoning.

## 7. Data model

All tables live in a private `tk` schema and carry `tenant_id`. The Supabase Data API is disabled so nothing bypasses the gateway.

| Group | Tables |
|---|---|
| Reference | `tenants`, `accounts`, `beneficiaries`, `invoices`, `fx_quotes`, `usd_rates`, `policies` |
| Financial | `proposals`, `journal_entries`, `settlements`, `exposure_entries`, `approvals` |
| Audit | `audit_records`, `chain_heads`, `checkpoints` |
| Agents | `runs`, `trace_events`, `llm_usage`, LangGraph checkpoint tables (schema `tk_graph`) |

Journal entries balance to zero per currency. FX transfers go through clearing accounts.

## 8. API

| Endpoint | Purpose |
|---|---|
| `POST /api/session`, `/session/role`, `/session/reset` | Sandbox and role |
| `POST /api/scenarios/{id}/run` | Run a scenario, streaming trace events |
| `GET /api/runs/{id}`, `POST /api/runs/{id}/resume` | Inspect or recover a run |
| `POST /api/proposals`, `GET /api/proposals/by-key/{key}` | Gateway |
| `GET /api/approvals`, `POST /api/approvals/{id}` | Approval queue |
| `GET /api/audit`, `/audit/verify`, `/audit/export`, `/audit/checkpoint` | Ledger |
| `POST /api/audit/tamper-demo` | Verify an altered copy |
| `POST /api/replay/decision`, `/replay/sequence` | Replay |
| `GET /api/metrics` | Header metrics from real rows |

Roles are Operator, Approver and Auditor. The switcher is a demo convenience, but permissions are enforced on the server. It is not real identity management.

## 9. Scenarios

| # | Scenario | Expected result |
|---|---|---|
| 1 | Split transfers: $25k x 3, then $30k, against a $100k daily corridor limit | 3 `ALLOW`, then `BLOCK` by EXP-001 at $105k |
| 2 | Two workers with different keys race for one invoice | 1 `ALLOW`, 1 `BLOCK` by INV-001, both audited, one settlement |
| 3 | Injected invoice swaps the bank account | `ESCALATE` by BEN-002, zero funds moved, investigator names the changed field |
| 4 | Scheduled liquidity sweep | `ALLOW`, balanced journal, verified receipt |
| 5 | Process fails after gateway commit, before the checkpoint | Resume finds the decision; exactly one payment |

Expected results are asserted by tests. The UI displays whatever the backend returned.

## 10. Hosting risks to test first

| Risk | Test or mitigation |
|---|---|
| Supabase transaction pooling lacks prepared statements and pipelining, which the LangGraph checkpointer may use | Disable prepared statements; test the checkpointer; use session pooling for it if needed |
| Custom database roles through the pooler | Test the read-only and gateway roles |
| Streaming on Vercel | Test; fall back to polling saved trace events |
| 5-minute request limit | Cap run length; interrupted runs can resume |
| Supabase pauses after a week of inactivity | Daily Vercel cron query |
| 500 MB database limit | Small seed data; at most 300 new sandboxes an hour |
| Gemini free quota runs out during judging | Usage caps and labeled fallback |

If Vercel fails these tests on day one, the backend moves to Render.

## 11. Not included

Real payment rails, live FX, production identity management, multi-region operation, sanctions screening, key rotation, a policy language, and PDF reports.
