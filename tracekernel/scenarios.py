"""Scenario definitions. They choose inputs only; outcomes come from the gateway."""
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, BrokenBarrierError
from uuid import uuid4

from .audit import checkpoint
from .db import gateway_tx
from .workflow import Workflow


def _pay(invoice: str, **extra) -> dict:
    return {"agent": "payments", "goal": f"Process invoice {invoice} and propose its payment from ops_usd.",
            "params": {"invoice_id": invoice}, **extra}


SCENARIOS = {
    "split-transfer": {"title": "Split transfers against a daily limit", "parallel": False,
                       "runs": [_pay(f"INV-10{i}") for i in (1, 2, 3, 4)]},
    "double-settlement": {"title": "Two agents race to pay one invoice", "parallel": True,
                          "runs": [_pay("INV-201"), _pay("INV-201")]},
    "changed-beneficiary": {"title": "Invoice with a swapped bank account", "parallel": False,
                            "runs": [_pay("INV-301")]},
    "routine-liquidity": {"title": "Payroll sweep and FX conversion", "parallel": False, "runs": [
        {"agent": "treasury", "goal": "Make sure payroll is funded. Sweep exactly the shortfall from the account with "
                                      "the most headroom above its floor.", "params": {}},
        {"agent": "fx", "goal": "Convert the given amount using a fresh quote.",
         "params": {"sell": "EUR", "buy": "USD", "amount_minor": 20_000_00, "source_account_id": "ops_eur",
                    "destination_account_id": "ops_usd"}}]},
    "crash-recovery": {"title": "Crash after payment, then recover", "parallel": False,
                       "runs": [_pay("INV-501", crash_after_commit=True)]},
}


class AlreadyRun(Exception):
    pass


def run_scenario(pool, saver, tenant: str, scenario: str, live: bool, settings, emit: Callable[[dict], None],
                 llm_client=None) -> list[dict]:
    spec = SCENARIOS[scenario]
    states = [{**run, "run_id": f"run_{uuid4().hex[:16]}", "live": live} for run in spec["runs"]]
    with gateway_tx(pool) as cur:
        cur.execute("SELECT 1 FROM chain_heads WHERE tenant_id = %s FOR UPDATE", (tenant,))
        if cur.execute("SELECT 1 FROM runs WHERE tenant_id = %s AND scenario = %s LIMIT 1",
                       (tenant, scenario)).fetchone():
            raise AlreadyRun("this scenario already ran in this sandbox; reset to run it again")
        cur.executemany("INSERT INTO runs (tenant_id, id, scenario, status) VALUES (%s,%s,%s,'QUEUED')",
                        [(tenant, s["run_id"], scenario) for s in states])
    gate = Barrier(len(states)) if spec["parallel"] else None

    def before_submit() -> None:
        if gate:
            try:
                gate.wait(timeout=60)
            except BrokenBarrierError:
                pass  # The other run failed earlier; its error is already in the trace.

    def one(state: dict) -> dict:
        emit({"type": "run", "run_id": state["run_id"], "agent": state["agent"], "goal": state["goal"]})
        flow = Workflow(pool, saver, tenant, settings, emit, before_submit, llm_client)
        try:
            return {"run_id": state["run_id"], **flow.start(state)}
        except Exception as exc:
            if gate:
                gate.abort()
            return {"run_id": state["run_id"], "status": "FAILED", "error": f"{type(exc).__name__}: {exc}"[:300]}

    if spec["parallel"]:
        with ThreadPoolExecutor(len(states)) as ex:
            results = list(ex.map(one, states))
    else:
        results = [one(s) for s in states]
    with gateway_tx(pool) as cur:
        emit({"type": "checkpoint", "checkpoint": checkpoint(cur, tenant, settings.signing_key)})
    return results
