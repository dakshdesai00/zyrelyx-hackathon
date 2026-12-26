"""Real races on separate connections, released together by a barrier."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from conftest import pay

from tracekernel import gateway as gw
from tracekernel.audit import public_key_hex, verify_chain
from tracekernel.db import gateway_tx
from tracekernel.replay import verify_history
from tracekernel.seed import create_sandbox


def race(pool, tenant, proposals):
    gate = Barrier(len(proposals))

    def go(p):
        gate.wait()
        return gw.submit(pool, tenant, p)

    with ThreadPoolExecutor(len(proposals)) as ex:
        return list(ex.map(go, proposals))


def count(pool, table, tenant):
    with gateway_tx(pool) as cur:
        return cur.execute(f"SELECT count(*) AS n FROM {table} WHERE tenant_id=%s", (tenant,)).fetchone()["n"]  # noqa: S608


def test_two_agents_cannot_settle_one_invoice(pool, chain):
    for _ in range(40):
        tenant = create_sandbox(pool)
        out = race(pool, tenant, [pay("INV-201", "agent-a"), pay("INV-201", "agent-b")])
        assert sorted(o["decision"] for o in out) == ["ALLOW", "BLOCK"]
        assert next(o for o in out if o["decision"] == "BLOCK")["violations"] == ["INV-001"]
        assert count(pool, "settlements", tenant) == 1
        assert len(chain(tenant)) == 3


def test_same_key_executes_once(pool):
    for _ in range(20):
        tenant = create_sandbox(pool)
        out = race(pool, tenant, [pay("INV-201")] * 6)
        assert len({o["decision_id"] for o in out}) == 1
        assert sum(not o["idempotent_replay"] for o in out) == 1


def test_parallel_transfers_cannot_exceed_the_cap(pool, chain, key):
    for _ in range(20):
        tenant = create_sandbox(pool)
        out = race(pool, tenant, [pay(i, f"k{n}") for n, i in enumerate(("INV-101", "INV-102", "INV-103", "INV-104"))])
        moved = sum(-int(o["receipt"]["postings"][0]["delta_minor"]) for o in out if o["receipt"])
        assert moved <= 100_000_00 and sum(o["decision"] == "BLOCK" for o in out) == 1
        records = chain(tenant)
        assert verify_chain(records, [], public_key_hex(key), tenant)["valid"]
        assert all(r["match"] for r in verify_history(records))
