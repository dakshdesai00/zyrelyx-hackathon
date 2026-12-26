import copy
import json

import pytest
from conftest import pay

from tracekernel import gateway as gw
from tracekernel.audit import checkpoint, public_key_hex, verify_chain
from tracekernel.canonical import audit_hash, canonical_bytes
from tracekernel.db import gateway_tx
from tracekernel.replay import verify_history, what_if_decision, what_if_sequence
from tracekernel.seed import POLICY


@pytest.fixture
def history(pool, tenant, chain, key):
    for i in ("INV-101", "INV-102", "INV-103", "INV-104", "INV-201"):
        gw.submit(pool, tenant, pay(i))
    out = gw.submit(pool, tenant, pay("INV-301"))
    gw.decide_approval(pool, tenant, out["proposal_id"], approve=True, approver="x", note="called vendor",
                       proposal_hash=out["proposal_hash"], policy_hash=out["policy_hash"])
    with gateway_tx(pool) as cur:
        point = checkpoint(cur, tenant, key)
    return tenant, chain(tenant), point


def rewrite(records):
    """An attacker who recomputes every hash after an edit."""
    prev = "0" * 64
    for r in records:
        body = json.loads(r["body"])
        body["prev_hash"] = prev
        r["body"], r["prev_hash"] = canonical_bytes(body).decode(), prev
        prev = r["curr_hash"] = audit_hash(r["body"].encode())
    return records


def edit(records):
    records[2]["body"] = records[2]["body"].replace("2500000", "2500001", 1)
    return records


@pytest.mark.parametrize("attack", [
    edit, lambda r: r[:3] + r[4:], lambda r: r[:2] + [r[3], r[2]] + r[4:], lambda r: r[:-1],
    lambda r: rewrite(edit(r)), lambda r: []])
def test_tampering_is_detected(history, key, attack):
    tenant, records, point = history
    assert verify_chain(records, [point], public_key_hex(key), tenant)["valid"]
    assert not verify_chain(attack(copy.deepcopy(records)), [point], public_key_hex(key), tenant)["valid"]


def test_known_limit_full_rewrite_passes_without_a_checkpoint(history, key):
    tenant, records, _ = history
    assert verify_chain(rewrite(edit(copy.deepcopy(records))), [], public_key_hex(key), tenant)["valid"]


def test_forged_checkpoint_is_rejected(history, key):
    tenant, records, point = history
    assert not verify_chain(records, [{**point, "hash": "0" * 64}], public_key_hex(key), tenant)["valid"]


def test_history_replays_exactly_from_genesis(pool, history, chain):
    tenant, records, _ = history
    out = verify_history(records)
    assert len(out) == 7 and all(r["match"] and r["snapshot_match"] and r["policy_match"] for r in out)
    same = what_if_sequence(records, POLICY.document())
    assert same["changed"] == 0 and same["policy_diff"] == []
    with gateway_tx(pool) as cur:
        live = {r["id"]: str(r["balance_minor"]) for r in
                cur.execute("SELECT id, balance_minor FROM accounts WHERE tenant_id=%s", (tenant,))}
    assert same["final_balances"] == live
    assert chain(tenant) == records


def test_replay_notices_a_forged_snapshot(history):
    _, records, _ = history
    forged = copy.deepcopy(records)
    body = json.loads(forged[3]["body"])
    body["payload"]["snapshot"]["exposure"]["corridor_daily_usd_minor"] = "0"
    forged[3]["body"] = canonical_bytes(body).decode()
    out = verify_history(rewrite(forged))
    assert [r["seq"] for r in out if not r["match"]] == [3]


def test_sequence_replay_shows_cascades_that_single_replay_misses(history):
    _, records, _ = history
    policy = POLICY.model_copy(update={"corridor_daily_usd_minor": {"USD>EUR": 55_000_00}}).document()
    result = what_if_sequence(records, policy)
    assert [r["replayed"] for r in result["decisions"]][:4] == ["EXECUTED", "EXECUTED", "BLOCKED", "BLOCKED"]
    assert result["first_divergence_seq"] == 3
    # A lower review threshold holds the first three, so the fourth no longer breaches the corridor limit.
    tight = POLICY.model_copy(update={"review_threshold_usd_minor": 24_000_00}).document()
    cascade = what_if_sequence(records, tight)["decisions"]
    assert [r["replayed"] for r in cascade[:4]] == ["ESCALATED"] * 4
    assert cascade[3]["cascaded"] and what_if_decision(records, 4, tight)["replayed"]["decision"] == "BLOCK"
