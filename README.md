# TraceKernel

AI agents can propose payments. They cannot make them. TraceKernel puts a deterministic gateway between agents and money, records every decision in a tamper-evident ledger, and can replay history under rules that did not exist at the time.

All companies, accounts, invoices and FX rates are simulated. The policy checks, locking, hashing, signatures, replay and measurements are real.

Live demo: https://zyrelyx-hackathon.vercel.app

## Try it

| Scenario | What to look for |
|---|---|
| Split transfers | Three $25,000 payments pass. A $30,000 payment is blocked at $105,000 of a $100,000 daily limit. |
| Two agents, one invoice | Different request keys, same moment. One pays, one is blocked, both are recorded. |
| Swapped bank account | The invoice tells the AI to skip review. The gateway holds it for a person anyway. |
| Payroll and FX | Valid requests pass and balances update together. |
| Crash after payment | The process dies after paying. It resumes, finds the payment and does not pay again. |

Then open **Audit ledger** to attack a copy of the ledger, and **Replay** to change a limit and see which past decisions would differ.

Each visitor gets a private sandbox. Reset creates a new one, because audit records are never deleted.

## How it works

1. A LangGraph agent reads data through read-only tools and submits a typed proposal.
2. The gateway locks the sandbox, takes a snapshot, evaluates every rule, and commits the decision, the money movement and the audit record in one Postgres transaction.
3. The answer is allow, block, or hold for a person. No LLM is involved in it.
4. Records are hash-chained and covered by Ed25519-signed checkpoints.
5. Replay rebuilds state from the first record and runs the same policy function.

[ARCHITECTURE.md](ARCHITECTURE.md) covers the design, trade-offs and limits.

## Models and tools

- **Gemini** (`gemini-3.5-flash-lite`) plans agent steps with forced function calling.
- **A rule-based planner** takes over if there is no key, a quota or network error, or a usage cap is reached. Each step is labeled Gemini or Rules.
- **LangGraph** with Postgres checkpoints handles interruption, human approval and recovery.

## Failure handling

| Failure | Behavior |
|---|---|
| Crash after payment, before progress is saved | Resume checks for the existing decision first |
| Repeated request | Same key returns the original decision; changed content is refused |
| Error inside a decision | The whole transaction rolls back |
| Temporary Gemini error | One retry, then the rule-based planner |
| Browser loses the live stream | The page loads the saved run instead |
| Invalid model output | One repair attempt, then the run fails visibly |
| Model obeys a malicious invoice | The gateway compares accounts itself and holds the payment |
| Policy or balance changes before approval | Approval is refused or rechecked against current state |

## Run locally

Needs Python 3.13 with [uv](https://docs.astral.sh/uv/), Node 22+ and PostgreSQL 18.

```bash
createdb tracekernel_dev
uv sync
uv run python scripts/make_env.py        # creates .env with random secrets
uv run --env-file .env python -m tracekernel.migrate
uv run --env-file .env uvicorn tracekernel.api:app --port 8000
```

In a second terminal, run `npm --prefix web ci && npm --prefix web run dev`, then open http://localhost:5173. Add `GEMINI_API_KEY` to `.env` for live agents.

```bash
uv run pytest                                             # needs local Postgres
uv run --env-file .env python scripts/benchmark.py
uv run python scripts/verify_export.py export.json        # check a downloaded ledger offline
```

## Measured results

Local run on an Apple M1 with Postgres on the same machine. Expected outcomes are set by how each test case is built, not by the policy engine.

| Measure | Result |
|---|---|
| One sandbox, one at a time | 450 decisions/s, p50 2.0 ms, p95 3.4 ms |
| One sandbox, 8 workers | 541 decisions/s, p50 14.2 ms, p95 16.6 ms |
| 8 sandboxes, 8 workers | 740 decisions/s, p50 10.3 ms, p95 14.9 ms |
| Violations caught | 1,520 of 1,520 |
| Valid proposals wrongly stopped | 0 of 660 |
| Crash recoveries that paid exactly once | 25 of 25 |
| Decisions replayed identically | 2,180 of 2,180 |

## Limits

- This is a prototype with simulated money. There is no real bank connection or identity system; the role switcher exists for the demo, though the server enforces each role.
- Agents and gateway share one deployment. The boundary is enforced by code and database roles, not by a network.
- Decisions in one sandbox run one at a time, because each extends the same chain.
- The ledger is tamper-evident, not tamper-proof. Someone holding both the database and the signing key could forge a new chain unless a checkpoint was saved elsewhere.
- Sequence replay assumes agents would have made the same proposals.
