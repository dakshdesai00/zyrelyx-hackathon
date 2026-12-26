"""Measure the gateway against proposals whose correct outcome is known by construction.

The expected outcome comes from how each case is built, not from the policy engine.
"""
import argparse
import json
import os
import pathlib
import platform
import random
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from langgraph.checkpoint.postgres import PostgresSaver  # noqa: E402

from tracekernel import gateway  # noqa: E402
from tracekernel.audit import checkpoint, load_chain, public_key_hex, verify_chain  # noqa: E402
from tracekernel.config import Settings  # noqa: E402
from tracekernel.db import gateway_tx, make_checkpoint_pool, make_pool  # noqa: E402
from tracekernel.models import Proposal  # noqa: E402
from tracekernel.replay import verify_history  # noqa: E402
from tracekernel.scenarios import run_scenario  # noqa: E402
from tracekernel.seed import account_ref, create_sandbox  # noqa: E402
from tracekernel.workflow import Workflow  # noqa: E402


def pay(amount: int, bene: str = "delta_print", **kw) -> Proposal:
    return Proposal(**{"idempotency_key": uuid4().hex, "agent_id": "bench", "action": "PAYMENT",
                       "source_account_id": "ops_usd", "beneficiary_id": bene,
                       "destination_fingerprint": account_ref(bene)[0], "amount_minor": amount, "currency": "USD",
                       "purpose": "benchmark", **kw})


def cases(n: int, rng: random.Random) -> list[tuple[str, Proposal]]:
    """Independent cases: valid payments are at most $2, so totals stay far below every limit."""
    makers = [
        ("ALLOW", lambda: pay(rng.randint(1, 200))),
        ("ALLOW", lambda: Proposal(idempotency_key=uuid4().hex, agent_id="bench", action="SWEEP",
                                   source_account_id="reserve_usd", destination_account_id="ops_usd",
                                   amount_minor=rng.randint(1, 200), currency="USD", purpose="benchmark")),
        ("BLOCK", lambda: pay(rng.randint(1, 200), "unknown_vendor")),
        ("BLOCK", lambda: pay(rng.randint(250_000_01, 400_000_00))),
        ("BLOCK", lambda: pay(rng.randint(20_000_01, 30_000_00), source_account_id="payroll_usd")),
        ("BLOCK", lambda: pay(rng.randint(1, 200), source_account_id="ops_eur")),
        ("ESCALATE", lambda: pay(rng.randint(1, 200), destination_fingerprint="acct_changed")),
    ]
    return [(want, make()) for want, make in (makers[i % len(makers)] for i in range(n))]


def cap_sequence() -> list[tuple[str, Proposal]]:
    """Two payments use $90,000 of the $100,000 corridor; one more cent than the rest must be refused."""
    return [("ALLOW", pay(45_000_00, "rhein_parts")), ("ALLOW", pay(45_000_00, "lyon_optics")),
            ("BLOCK", pay(10_000_01, "milano_steel")), ("ALLOW", pay(10_000_00, "milano_steel"))]


def drive(pool, jobs: list[tuple[str, str, Proposal]], workers: int) -> dict:
    def one(job):
        tenant, want, proposal = job
        began = time.perf_counter()
        got = gateway.submit(pool, tenant, proposal)["decision"]
        return want, got, (time.perf_counter() - began) * 1000

    began = time.perf_counter()
    with ThreadPoolExecutor(workers) as ex:
        out = list(ex.map(one, jobs))
    elapsed = time.perf_counter() - began
    ms = sorted(x[2] for x in out)
    bad, good = [x for x in out if x[0] != "ALLOW"], [x for x in out if x[0] == "ALLOW"]
    return {"proposals": len(out), "workers": workers, "per_second": round(len(out) / elapsed, 1),
            "latency_ms": {"p50": round(statistics.median(ms), 2), "p95": round(ms[int(len(ms) * .95)], 2),
                           "p99": round(ms[int(len(ms) * .99)], 2)},
            "violations_caught": f"{sum(w == g for w, g, _ in bad)}/{len(bad)}",
            "false_rejections": f"{sum(g != 'ALLOW' for _, g, _ in good)}/{len(good)}"}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=700)
    ap.add_argument("--recoveries", type=int, default=25)
    ap.add_argument("--location", default="local")
    args = ap.parse_args()
    url, rng, key = os.environ["TK_DATABASE_URL"], random.Random(7), Ed25519PrivateKey.generate()
    report = {"machine": f"{platform.machine()} {platform.system()} {platform.release()}", "location": args.location,
              "python": platform.python_version()}
    with make_pool(url) as pool, make_checkpoint_pool(os.environ.get("TK_CHECKPOINT_URL") or url) as graph_pool:
        gateway.find_by_key(pool, create_sandbox(pool), "warm")
        one = create_sandbox(pool)
        report["one_sandbox_sequential"] = drive(pool, [(one, *c) for c in cases(args.n, rng)], 1)
        busy = create_sandbox(pool)
        report["one_sandbox_contended"] = drive(pool, [(busy, *c) for c in cases(args.n, rng)], 8)
        many = [create_sandbox(pool) for _ in range(8)]
        report["many_sandboxes"] = drive(pool, [(many[i % 8], *c) for i, c in enumerate(cases(args.n, rng))], 8)
        capped = [create_sandbox(pool) for _ in range(20)]
        report["cumulative_cap"] = drive(pool, [(t, *c) for t in capped for c in cap_sequence()], 1)

        saver, settings = PostgresSaver(graph_pool), Settings(url, url, key, b"x" * 32)
        recovered = 0
        for _ in range(args.recoveries):
            t = create_sandbox(pool)
            [r] = run_scenario(pool, saver, t, "crash-recovery", False, settings, lambda e: None)
            done = Workflow(pool, saver, t, settings).resume(r["run_id"])
            with gateway_tx(pool) as cur:
                paid = cur.execute("SELECT count(*) AS n FROM settlements WHERE tenant_id = %s", (t,)).fetchone()["n"]
            recovered += done["outcome"] == "EXECUTED" and paid == 1
        report["crash_recoveries_paid_exactly_once"] = f"{recovered}/{args.recoveries}"

        checked = matched = 0
        chains_ok = True
        for t in [one, busy, *many, *capped]:
            with gateway_tx(pool) as cur:
                point, chain = checkpoint(cur, t, key), load_chain(cur, t)
            chains_ok &= verify_chain(chain, [point], public_key_hex(key), t)["valid"]
            history = verify_history(chain)
            checked, matched = checked + len(history), matched + sum(h["match"] for h in history)
        report["audit"] = {"all_chains_valid": chains_ok, "decisions_replayed_identically": f"{matched}/{checked}"}
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
