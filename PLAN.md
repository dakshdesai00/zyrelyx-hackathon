# TraceKernel Build Plan

Deadline: Dec 31, 2026, 20:45 IST (7:15 AM PST). Feature freeze: Dec 30, 20:00 IST. Target submission: Dec 31, 14:00 IST.

Each stage has an exit gate. If a gate fails, fix it or cut scope before moving on.

## Needed from Daksh

| Item | Needed by |
|---|---|
| Approval of `ARCHITECTURE.md` and this plan | Before any code |
| OK to install Postgres with Homebrew | Stage 0 |
| Supabase project in US East | Stage 0 |
| Vercel account and public GitHub repository | Stage 0 |
| Gemini API key, placed in a local `.env` and never in chat | Stage 3 |
| Devpost rules: video length, eligibility, prior work, sponsor terms | Dec 29 |
| Video recording and final Devpost submission | Dec 31 |

## Stage 0: Foundations and hosting test (Dec 27)

- Initialize git, Python 3.13 project, frontend, `.env.example`, `.gitignore`
- Install local Postgres; create the schema, roles and migrations
- Deploy a skeleton to Vercel and Supabase; test every risk in Architecture section 10

**Gate:** the live URL reads and writes Postgres; a row lock blocks a second connection; a LangGraph checkpoint survives a restart. Otherwise switch to Render.

## Stage 1: Gateway core (Dec 27-28)

- Pure policy engine and all rules
- Transaction algorithm, journal, idempotency, settlements, approvals
- Canonical JSON, hash chain, signed checkpoints

**Gate:** tests pass against real Postgres for limits, duplicates, balances, beneficiaries and approvals. Repeated races from separate connections never settle an invoice twice or exceed a cap.

## Stage 2: Verification and replay (Dec 28)

- Chain verification, tamper demo, offline verifier script
- Snapshot rebuild from genesis; single-decision and sequence what-if
- Benchmark script

**Gate:** each tampering type in Architecture section 4 marked as detected is caught; every recorded decision replays identically; replay leaves both ledgers unchanged.

## Stage 3: Agents and scenarios (Dec 29)

- Tools, four agents, graph, traces, usage caps
- Deterministic planner first, then Gemini
- Five scenarios, sandboxes and roles

**Gate:** all scenarios give the expected result in both modes, and crash recovery produces exactly one payment.

## Stage 4: Interface (Dec 29-30)

- Scenario Lab with live traces, Audit Ledger, Replay, Approval Queue
- Header metrics, plus loading, empty and error states

**Gate:** in a private browser window on the live site, someone new can complete every scenario without instructions. Two windows do not affect each other. Freeze at 20:00 IST on Dec 30.

## Stage 5: Submission (Dec 31)

- Clean-checkout setup test and full live test
- README, architecture diagram, measured benchmark results, known limits
- Video, then Devpost submission

**Gate:** submitted by 14:00 IST, leaving time for problems.

## Test coverage

| Requirement | Test |
|---|---|
| Cumulative and individual limits | Boundary values: below, equal, one minor unit above |
| Duplicate request | Same key and payload returns the original; changed payload returns 409 |
| Concurrent settlement | Separate connections and different keys, repeated many times |
| Concurrent cap | Parallel transfers that fit alone but not together |
| Beneficiary | Changed proposal destination; changed invoice remit-to |
| Approval | Stale balance, changed proposal, wrong role |
| Balance and valid execution | Insufficient funds; journals sum to zero per currency |
| Hash chain | Edit, reorder, middle delete, tail delete, full rewrite |
| Replay | Identical results; snapshot rebuild; sequence divergence |
| Recovery | Failure before submit, after commit, and while awaiting approval |
| Isolation | One sandbox cannot read or change another |
| Agent permissions | Agent database role cannot write ledger or audit tables |

## Benchmark

Hundreds of generated proposals with known expected outcomes. It reports throughput, p50/p95/p99 gateway latency, violation detection, false rejections, recovery success and audit integrity. Results are split into one busy tenant and many tenants, with hardware and location stated. Only measured numbers are published.

Expected outcomes come from the generator, not from the policy engine, so the engine is not grading itself.

## Cut order

1. Policy editing form (offer preset policy versions instead)
2. Audit export
3. Rolling 24-hour limit
4. Live streaming (poll instead)

**Never cut:** concurrency tests, sequence replay, crash recovery, trace labels, sandbox isolation.
