import copy

import pytest

from tracekernel.canonical import canonical_bytes, doc_hash
from tracekernel.models import Policy, Proposal
from tracekernel.policy import effects, evaluate

NOW = "2026-12-27T10:00:00.000000Z"
POLICY = Policy(name="p", per_transaction_usd_minor=25_000_000, review_threshold_usd_minor=5_000_000,
                corridor_daily_usd_minor={"USD>EUR": 10_000_000}, corridor_daily_default_usd_minor=50_000_000,
                counterparty_daily_usd_minor=20_000_000, rolling_24h_usd_minor=50_000_000,
                fx_max_age_seconds=60, fx_max_deviation_bps=50).document()


def payment(amount=3_000_000, **kw):
    base = {"idempotency_key": "k", "agent_id": "a", "action": "PAYMENT", "source_account_id": "ops",
            "beneficiary_id": "acme", "destination_fingerprint": "good", "amount_minor": amount,
            "currency": "USD", "purpose": "x"}
    return Proposal(**{**base, **kw}).document()


def snap(**kw):
    account = {"status": "ACTIVE", "currency": "USD", "balance_minor": "90000000", "floor_minor": "0"}
    base = {"source": account, "destination": None, "invoice": None, "quote": None, "usd_rate": "1",
            "beneficiary": {"status": "APPROVED", "currency": "EUR", "mandate_fingerprint": "good"},
            "exposure": {"corridor_daily_usd_minor": "0", "counterparty_daily_usd_minor": "0",
                         "rolling_24h_usd_minor": "0"}, "approved": False}
    return {**copy.deepcopy(base), **kw}


def exposure(corridor):
    return {"corridor_daily_usd_minor": str(corridor), "counterparty_daily_usd_minor": "0",
            "rolling_24h_usd_minor": "0"}


@pytest.mark.parametrize("used,expected", [(6_999_999, "ALLOW"), (7_000_000, "ALLOW"), (7_000_001, "BLOCK")])
def test_corridor_boundary(used, expected):
    out = evaluate(payment(), snap(exposure=exposure(used)), POLICY, NOW)
    assert out["decision"] == expected
    assert out["violations"] == ([] if expected == "ALLOW" else ["EXP-001"])


@pytest.mark.parametrize("amount,expected", [(5_000_000, "ALLOW"), (5_000_001, "ESCALATE")])
def test_review_boundary(amount, expected):
    assert evaluate(payment(amount), snap(), POLICY, NOW)["decision"] == expected


def test_changed_destination_and_changed_invoice_both_escalate():
    assert evaluate(payment(destination_fingerprint="evil"), snap(), POLICY, NOW)["violations"] == ["BEN-002"]
    invoice = {"status": "OPEN", "amount_minor": "3000000", "currency": "USD", "beneficiary_id": "acme",
               "remit_fingerprint": "evil"}
    out = evaluate(payment(invoice_id="i"), snap(invoice=invoice), POLICY, NOW)
    assert (out["decision"], out["violations"]) == ("ESCALATE", ["BEN-002"])


def test_approval_waives_escalation_but_never_block():
    bad = payment(destination_fingerprint="evil")
    assert evaluate(bad, snap(approved=True), POLICY, NOW)["decision"] == "ALLOW"
    out = evaluate(bad, snap(approved=True, exposure=exposure(9_000_000)), POLICY, NOW)
    assert out["decision"] == "BLOCK"


def test_missing_entities_block_instead_of_crashing():
    out = evaluate(payment(), snap(source=None, beneficiary=None), POLICY, NOW)
    assert out["decision"] == "BLOCK" and {"ACC-001", "BEN-001"} <= set(out["violations"])


@pytest.mark.parametrize("rate,at,expected", [
    ("0.9200", NOW, "ALLOW"), ("0.9700", NOW, "ESCALATE"),
    ("0.9200", "2026-12-27T09:58:59.000000Z", "ESCALATE")])
def test_fx(rate, at, expected):
    p = Proposal(idempotency_key="k", agent_id="a", action="FX_TRANSFER", source_account_id="ops",
                 destination_account_id="eur", amount_minor=1_000_001, currency="USD", quote_id="q",
                 purpose="x").document()
    dest = {"status": "ACTIVE", "currency": "EUR", "balance_minor": "0", "floor_minor": "0"}
    quote = {"sell": "USD", "buy": "EUR", "rate": rate, "reference_rate": "0.9200", "quoted_at": at}
    s = snap(destination=dest, quote=quote)
    assert evaluate(p, s, POLICY, NOW)["decision"] == expected
    totals = {}
    for line in effects(p, s)["postings"]:
        totals[line["currency"]] = totals.get(line["currency"], 0) + int(line["delta_minor"])
    assert set(totals.values()) == {0}


def test_evaluate_is_repeatable_and_does_not_mutate_inputs():
    p, s = payment(), snap()
    before = doc_hash([p, s, POLICY])
    assert evaluate(p, s, POLICY, NOW) == evaluate(p, s, POLICY, NOW)
    assert doc_hash([p, s, POLICY]) == before


def test_canonical_json():
    assert canonical_bytes({"b": 1, "a": "é"}) == '{"a":"é","b":1}'.encode()
    with pytest.raises(TypeError):
        canonical_bytes({"a": [1.0]})


@pytest.mark.parametrize("bad", [{"amount_minor": 1.5}, {"amount_minor": "5"}, {"amount_minor": 0},
                                 {"extra": 1}, {"destination_account_id": "x"}])
def test_bad_proposals_are_rejected(bad):
    with pytest.raises(ValueError):
        payment(**bad)
