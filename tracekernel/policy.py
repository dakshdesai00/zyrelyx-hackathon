"""Pure policy engine: no database, network, clock or randomness.

Live decisions and replay both call `evaluate`. All inputs are plain
documents, so whatever was hashed is exactly what is evaluated.
"""
from datetime import timedelta
from decimal import ROUND_HALF_EVEN, ROUND_UP, Decimal

from .canonical import parse_ts

ENGINE_VERSION = "1"
ALLOW, BLOCK, ESCALATE = "ALLOW", "BLOCK", "ESCALATE"


def usd_minor(amount_minor: str, usd_rate: str) -> int:
    """USD equivalent, rounded up so rounding can never hide exposure."""
    return int((Decimal(amount_minor) * Decimal(usd_rate)).to_integral_value(ROUND_UP))


def converted_minor(amount_minor: str, rate: str) -> int:
    return int((Decimal(amount_minor) * Decimal(rate)).to_integral_value(ROUND_HALF_EVEN))


def corridor(proposal: dict, snapshot: dict) -> str | None:
    if proposal["action"] == "SWEEP":
        return None
    target = snapshot["beneficiary"] if proposal["action"] == "PAYMENT" else snapshot["destination"]
    return f"{proposal['currency']}>{target['currency']}" if target else None


def effects(proposal: dict, snapshot: dict) -> dict:
    """What an ALLOW does to state. Shared by live execution and replay."""
    amount = int(proposal["amount_minor"])
    source, ccy = proposal["source_account_id"], proposal["currency"]
    postings = [{"account": source, "currency": ccy, "delta_minor": str(-amount)}]
    if proposal["action"] == "PAYMENT":
        postings.append({"account": f"external:{proposal['beneficiary_id']}", "currency": ccy,
                         "delta_minor": str(amount)})
    elif proposal["action"] == "SWEEP":
        postings.append({"account": proposal["destination_account_id"], "currency": ccy,
                         "delta_minor": str(amount)})
    else:
        quote = snapshot["quote"]
        bought = converted_minor(proposal["amount_minor"], quote["rate"])
        postings += [
            {"account": f"clearing:{ccy}", "currency": ccy, "delta_minor": str(amount)},
            {"account": f"clearing:{quote['buy']}", "currency": quote["buy"], "delta_minor": str(-bought)},
            {"account": proposal["destination_account_id"], "currency": quote["buy"],
             "delta_minor": str(bought)},
        ]
    exposure = None
    if proposal["action"] != "SWEEP":
        exposure = {"usd_minor": str(usd_minor(proposal["amount_minor"], snapshot["usd_rate"])),
                    "corridor": corridor(proposal, snapshot), "counterparty": proposal["beneficiary_id"]}
    return {"postings": postings, "exposure": exposure, "settles_invoice": proposal["invoice_id"]}


def evaluate(proposal: dict, snapshot: dict, policy: dict, as_of: str) -> dict:
    results: list[dict] = []

    def rule(rule_id: str, ok: bool, on_fail: str, message: str, **evidence) -> None:
        results.append({"rule": rule_id, "outcome": "PASS" if ok else on_fail,
                        "message": message, "evidence": evidence})

    action = proposal["action"]
    amount = int(proposal["amount_minor"])
    usd = usd_minor(proposal["amount_minor"], snapshot["usd_rate"])
    source, dest = snapshot["source"], snapshot["destination"]
    bene, invoice, quote = snapshot["beneficiary"], snapshot["invoice"], snapshot["quote"]

    problems = []
    if source is None:
        problems.append("source account not found")
    else:
        if source["status"] != "ACTIVE":
            problems.append("source account is not active")
        if source["currency"] != proposal["currency"]:
            problems.append("currency does not match source account")
    if action != "PAYMENT":
        if dest is None:
            problems.append("destination account not found")
        else:
            if dest["status"] != "ACTIVE":
                problems.append("destination account is not active")
            if action == "SWEEP" and dest["currency"] != proposal["currency"]:
                problems.append("sweep must stay in one currency")
    rule("ACC-001", not problems, BLOCK, "; ".join(problems) or "accounts are valid")

    balance = int(source["balance_minor"]) if source else 0
    floor = int(source["floor_minor"]) if source else 0
    rule("BAL-001", balance >= amount, BLOCK, "balance covers the amount" if balance >= amount
         else "insufficient balance", balance_minor=str(balance), amount_minor=str(amount))
    rule("LIQ-001", balance - amount >= floor, BLOCK, "source stays above its liquidity floor"
         if balance - amount >= floor else "would breach the liquidity floor",
         balance_after_minor=str(balance - amount), floor_minor=str(floor))

    def limit(rule_id: str, used: int, cap: int, on_fail: str, label: str, **extra) -> None:
        total = used + usd
        rule(rule_id, total <= cap, on_fail, f"within {label}" if total <= cap else f"exceeds {label}",
             used_usd_minor=str(used), this_usd_minor=str(usd), total_usd_minor=str(total),
             limit_usd_minor=str(cap), **extra)

    limit("AMT-001", 0, int(policy["per_transaction_usd_minor"]), BLOCK, "per-transaction limit")
    limit("AMT-002", 0, int(policy["review_threshold_usd_minor"]), ESCALATE, "human review threshold")

    if action != "SWEEP":
        used = snapshot["exposure"]
        lane = corridor(proposal, snapshot)
        cap = policy["corridor_daily_usd_minor"].get(lane, policy["corridor_daily_default_usd_minor"])
        limit("EXP-001", int(used["corridor_daily_usd_minor"]), int(cap), BLOCK,
              "daily corridor limit", corridor=lane)
        if action == "PAYMENT":
            limit("EXP-002", int(used["counterparty_daily_usd_minor"]),
                  int(policy["counterparty_daily_usd_minor"]), BLOCK, "daily counterparty limit")
        limit("EXP-003", int(used["rolling_24h_usd_minor"]), int(policy["rolling_24h_usd_minor"]), BLOCK,
              "rolling 24-hour limit")

    if action == "PAYMENT":
        listed = bene is not None and bene["status"] == "APPROVED"
        rule("BEN-001", listed, BLOCK, "beneficiary is approved" if listed else "beneficiary is not approved")
        if bene is not None:
            mandate = bene["mandate_fingerprint"]
            changed = []
            if proposal["destination_fingerprint"] != mandate:
                changed.append("proposal.destination_fingerprint")
            if invoice is not None and invoice["remit_fingerprint"] != mandate:
                changed.append("invoice.remit_fingerprint")
            rule("BEN-002", not changed, ESCALATE, "destination matches the approved mandate" if not changed
                 else "destination differs from the approved mandate", changed_fields=changed,
                 mandate_fingerprint=mandate, proposed_fingerprint=proposal["destination_fingerprint"],
                 invoice_fingerprint=invoice["remit_fingerprint"] if invoice else None)

    if proposal["invoice_id"] is not None:
        settled = invoice is not None and invoice["status"] == "SETTLED"
        rule("INV-001", not settled, BLOCK, "invoice is already settled" if settled
             else "invoice is not settled", invoice_id=proposal["invoice_id"])
        wrong = ["invoice not found"] if invoice is None else [
            name for name, bad in (
                ("amount", invoice["amount_minor"] != proposal["amount_minor"]),
                ("currency", invoice["currency"] != proposal["currency"]),
                ("beneficiary", invoice["beneficiary_id"] != proposal["beneficiary_id"])) if bad]
        rule("INV-002", not wrong, BLOCK, "proposal matches the invoice" if not wrong
             else "proposal does not match the invoice", mismatches=wrong)

    if action == "FX_TRANSFER":
        pair_ok = (quote is not None and dest is not None and quote["sell"] == proposal["currency"]
                   and quote["buy"] == dest["currency"])
        rule("FX-002", pair_ok, BLOCK, "quote matches the currency pair" if pair_ok
             else "quote is missing or for another currency pair")
        if pair_ok:
            age = parse_ts(as_of) - parse_ts(quote["quoted_at"])
            fresh = timedelta(0) <= age <= timedelta(seconds=policy["fx_max_age_seconds"])
            ref = Decimal(quote["reference_rate"])
            deviation = abs(Decimal(quote["rate"]) - ref) / ref * 10000
            near = deviation <= policy["fx_max_deviation_bps"]
            rule("FX-001", fresh and near, ESCALATE, "quote is fresh and near reference" if fresh and near
                 else "quote is stale or abnormal", age_seconds=str(int(age.total_seconds())),
                 deviation_bps=str(deviation.quantize(Decimal("0.01"))),
                 max_deviation_bps=str(policy["fx_max_deviation_bps"]))

    if snapshot["approved"]:
        for item in results:
            if item["outcome"] == ESCALATE:
                item["outcome"] = "WAIVED"
    outcomes = {r["outcome"] for r in results}
    decision = BLOCK if BLOCK in outcomes else ESCALATE if ESCALATE in outcomes else ALLOW
    return {"decision": decision, "engine_version": ENGINE_VERSION,
            "violations": [r["rule"] for r in results if r["outcome"] == decision and decision != ALLOW],
            "rules": results}
