import psycopg
import pytest
from conftest import pay

from tracekernel import gateway as gw
from tracekernel.db import agent_tx, gateway_tx
from tracekernel.models import Proposal
from tracekernel.seed import POLICY, create_sandbox


def scalar(pool, query, *args):
    with gateway_tx(pool) as cur:
        return next(iter(cur.execute(query, args).fetchone().values()))


def balance(pool, tenant, account="ops_usd"):
    return scalar(pool, "SELECT balance_minor FROM accounts WHERE tenant_id=%s AND id=%s", tenant, account)


def approve(pool, tenant, out, **kw):
    args = {"approve": True, "approver": "approver", "note": "ok", "proposal_hash": out["proposal_hash"],
            "policy_hash": out["policy_hash"], **kw}
    return gw.decide_approval(pool, tenant, out["proposal_id"], **args)


def test_split_transfers_hit_the_corridor_limit(pool, tenant):
    out = [gw.submit(pool, tenant, pay(f"INV-10{i}")) for i in (1, 2, 3, 4)]
    assert [o["decision"] for o in out] == ["ALLOW", "ALLOW", "ALLOW", "BLOCK"]
    assert out[3]["violations"] == ["EXP-001"]
    evidence = next(r for r in out[3]["rules"] if r["rule"] == "EXP-001")["evidence"]
    assert (evidence["total_usd_minor"], evidence["limit_usd_minor"]) == ("10500000", "10000000")
    assert balance(pool, tenant) == 425_000_00


def test_idempotency(pool, tenant):
    first = gw.submit(pool, tenant, pay("INV-201"))
    again = gw.submit(pool, tenant, pay("INV-201"))
    assert again["idempotent_replay"] and again["decision_id"] == first["decision_id"]
    assert balance(pool, tenant) == 482_000_00
    with pytest.raises(gw.Conflict):
        gw.submit(pool, tenant, pay("INV-201", purpose="something else"))


def test_changed_account_moves_nothing_until_approved(pool, tenant):
    out = gw.submit(pool, tenant, pay("INV-301"))
    assert (out["decision"], out["violations"]) == ("ESCALATE", ["BEN-002"])
    assert balance(pool, tenant) == 500_000_00
    assert approve(pool, tenant, out)["decision"] == "ALLOW"
    assert balance(pool, tenant) == 458_000_00
    with pytest.raises(gw.Conflict):
        approve(pool, tenant, out)


def test_rejection_and_stale_approvals(pool, tenant):
    out = gw.submit(pool, tenant, pay("INV-301"))
    with pytest.raises(gw.Conflict, match="differs"):
        approve(pool, tenant, out, proposal_hash="0" * 64)
    gw.activate_policy(pool, tenant, POLICY.model_copy(update={"name": "v2"}))
    with pytest.raises(gw.Conflict, match="policy changed"):
        approve(pool, tenant, out)
    active = scalar(pool, "SELECT hash FROM policies WHERE tenant_id=%s AND active", tenant)
    assert approve(pool, tenant, out, approve=False, policy_hash=active)["status"] == "REJECTED"
    assert balance(pool, tenant) == 500_000_00


def test_approval_cannot_override_a_block_that_appeared_later(pool, tenant):
    out = gw.submit(pool, tenant, pay("INV-301"))
    drain = Proposal(idempotency_key="d", agent_id="t", action="SWEEP", source_account_id="ops_usd",
                     destination_account_id="reserve_usd", amount_minor=50_000_00, currency="USD", purpose="x")
    for i in range(9):
        assert gw.submit(pool, tenant, drain.model_copy(update={"idempotency_key": f"d{i}"}))["decision"] == "ALLOW"
    late = approve(pool, tenant, out)
    assert late["decision"] == "BLOCK" and "LIQ-001" in late["violations"]


def test_sweep_and_fx_journals_balance(pool, tenant):
    sweep = Proposal(idempotency_key="s", agent_id="treasury", action="SWEEP", source_account_id="reserve_usd",
                     destination_account_id="payroll_usd", amount_minor=40_000_00, currency="USD", purpose="Payroll")
    assert gw.submit(pool, tenant, sweep)["decision"] == "ALLOW"
    with gateway_tx(pool) as cur:
        cur.execute("INSERT INTO fx_quotes (tenant_id,id,sell,buy,rate,reference_rate) "
                    "VALUES (%s,'q1','USD','EUR','0.9210','0.9217')", (tenant,))
    fx = Proposal(idempotency_key="f", agent_id="fx", action="FX_TRANSFER", source_account_id="ops_usd",
                  destination_account_id="ops_eur", amount_minor=10_000_01, currency="USD", quote_id="q1", purpose="x")
    assert gw.submit(pool, tenant, fx)["decision"] == "ALLOW"
    assert balance(pool, tenant, "payroll_usd") == 60_000_00
    assert scalar(pool, "SELECT count(*) FROM (SELECT 1 FROM journal_entries WHERE tenant_id=%s "
                  "GROUP BY proposal_id, currency HAVING sum(delta_minor) <> 0) x", tenant) == 0


def test_insufficient_balance(pool, tenant):
    out = gw.submit(pool, tenant, pay("INV-501", source_account_id="payroll_usd", amount_minor=20_000_01))
    assert out["decision"] == "BLOCK" and "BAL-001" in out["violations"]


def test_failure_mid_transaction_leaves_nothing_behind(pool, tenant, monkeypatch):
    monkeypatch.setattr(gw, "append", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError):
        gw.submit(pool, tenant, pay("INV-201"))
    monkeypatch.undo()
    assert balance(pool, tenant) == 500_000_00 and gw.find_by_key(pool, tenant, "pay-INV-201") is None
    assert gw.submit(pool, tenant, pay("INV-201"))["decision"] == "ALLOW"


def test_sandboxes_are_isolated(pool, tenant):
    other = create_sandbox(pool)
    gw.submit(pool, tenant, pay("INV-201"))
    assert balance(pool, other) == 500_000_00 and gw.find_by_key(pool, other, "pay-INV-201") is None


@pytest.mark.parametrize("statement", [
    "UPDATE accounts SET balance_minor = 1", "INSERT INTO settlements VALUES ('a','b','c')",
    "DELETE FROM audit_records", "SELECT * FROM checkpoints"])
def test_agent_role_cannot_touch_ledgers(pool, statement):
    with pytest.raises(psycopg.Error), agent_tx(pool) as cur:
        cur.execute(statement)


def test_agent_role_lacks_write_grants_even_without_read_only(pool):
    with pytest.raises(psycopg.errors.InsufficientPrivilege), gateway_tx(pool) as cur:
        cur.execute("RESET ROLE")
        cur.execute("SET LOCAL ROLE tk_agent")
        cur.execute("UPDATE accounts SET balance_minor = 1")


def test_even_the_owner_cannot_edit_audit_rows(pool, tenant):
    with pytest.raises(psycopg.errors.RaiseException), pool.connection() as conn:
        conn.execute("UPDATE tk.audit_records SET kind = 'X' WHERE tenant_id = %s", (tenant,))
