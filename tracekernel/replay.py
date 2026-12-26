"""Replay from the audit chain alone. Pure: it cannot write to any ledger."""
import json
from datetime import timedelta

from .canonical import doc_hash, parse_ts
from .policy import ALLOW, corridor, effects, evaluate

FINAL = {"ALLOW": "EXECUTED", "BLOCK": "BLOCKED", "ESCALATE": "ESCALATED"}


class State:
    """Balances, mandates, invoices and exposure folded from chain records."""

    def __init__(self, genesis: dict):
        doc = json.loads(json.dumps(genesis))
        self.accounts, self.beneficiaries = doc["accounts"], doc["beneficiaries"]
        self.invoices, self.usd_rates, self.policy = doc["invoices"], doc["usd_rates"], doc["policy"]
        self.exposure: list[dict] = []

    def snapshot(self, proposal: dict, as_of: str, quote: dict | None, approved: bool) -> dict:
        def copy(table: dict, key: str | None):
            return dict(table[key]) if key in table else None

        snap = {"source": copy(self.accounts, proposal["source_account_id"]),
                "destination": copy(self.accounts, proposal["destination_account_id"]),
                "beneficiary": copy(self.beneficiaries, proposal["beneficiary_id"]),
                "invoice": copy(self.invoices, proposal["invoice_id"]), "quote": quote,
                "usd_rate": self.usd_rates[proposal["currency"]], "approved": approved}
        now, lane = parse_ts(as_of), corridor(proposal, snap)
        recent = [e for e in self.exposure if parse_ts(e["at"]) > now - timedelta(hours=24)]
        today = [e for e in recent if e["at"][:10] == as_of[:10]]

        def total(rows) -> str:
            return str(sum(int(e["usd_minor"]) for e in rows))

        party = proposal["beneficiary_id"]
        snap["exposure"] = {
            "corridor_daily_usd_minor": total(e for e in today if lane and e["corridor"] == lane),
            "counterparty_daily_usd_minor": total(e for e in today if party and e["counterparty"] == party),
            "rolling_24h_usd_minor": total(recent)}
        return snap

    def apply(self, receipt: dict, at: str) -> None:
        for posting in receipt["postings"]:
            if posting["account"] in self.accounts:
                account = self.accounts[posting["account"]]
                account["balance_minor"] = str(int(account["balance_minor"]) + int(posting["delta_minor"]))
        if receipt["exposure"]:
            self.exposure.append({**receipt["exposure"], "at": at})
        if receipt["settles_invoice"]:
            self.invoices[receipt["settles_invoice"]]["status"] = "SETTLED"


def verify_history(chain: list[dict]) -> list[dict]:
    """Rebuild every snapshot from genesis and re-evaluate it under the policy of the time."""
    bodies = [json.loads(r["body"]) for r in chain]
    state, out = State(bodies[0]["payload"]), []
    for body in bodies[1:]:
        data = body["payload"]
        if body["kind"] == "POLICY_ACTIVATED":
            state.policy = data["policy"]
        elif body["kind"] == "DECISION":
            # A quote is an external input, so it is taken from the record rather than derived.
            snap = state.snapshot(data["proposal"], body["at"], data["snapshot"]["quote"],
                                  data["approval"] is not None)
            verdict = evaluate(data["proposal"], snap, state.policy, body["at"])
            receipt = effects(data["proposal"], snap) if verdict["decision"] == ALLOW else None
            out.append({"seq": body["seq"], "proposal_id": data["proposal_id"],
                        "original": data["evaluation"]["decision"], "replayed": verdict["decision"],
                        "snapshot_match": snap == data["snapshot"],
                        "policy_match": doc_hash(state.policy) == data["policy_hash"],
                        "match": snap == data["snapshot"] and verdict == data["evaluation"]
                        and receipt == data["receipt"]})
            if data["receipt"]:
                state.apply(data["receipt"], body["at"])
    return out


def policy_diff(old: dict, new: dict, prefix: str = "") -> list[dict]:
    out = []
    for key in sorted(old.keys() | new.keys()):
        a, b = old.get(key), new.get(key)
        if isinstance(a, dict) and isinstance(b, dict):
            out += policy_diff(a, b, f"{prefix}{key}.")
        elif a != b:
            out.append({"field": prefix + key, "old": a, "new": b})
    return out


def what_if_decision(chain: list[dict], seq: int, policy: dict) -> dict:
    """Direct effect of a policy on one decision, with the recorded state unchanged."""
    body = json.loads(chain[seq]["body"])
    if body["kind"] != "DECISION":
        raise ValueError("record is not a decision")
    data = body["payload"]
    verdict = evaluate(data["proposal"], data["snapshot"], policy, body["at"])
    return {"seq": seq, "proposal_id": data["proposal_id"], "original": data["evaluation"], "replayed": verdict,
            "changed": verdict["decision"] != data["evaluation"]["decision"]}


def what_if_sequence(chain: list[dict], policy: dict) -> dict:
    """Re-run all proposals from genesis under one policy, letting earlier changes cascade."""
    bodies = [json.loads(r["body"]) for r in chain]
    state, rows, active = State(bodies[0]["payload"]), {}, bodies[0]["payload"]["policy"]
    for body in bodies[1:]:
        data = body["payload"]
        if body["kind"] == "POLICY_ACTIVATED":
            active = data["policy"]
            continue
        if body["kind"] == "APPROVAL_REJECTED":
            row = rows[data["proposal_id"]]
            row["original"] = "REJECTED"
            if row["replayed"] == "ESCALATED":
                row["replayed"] = "REJECTED"
            continue
        if body["kind"] != "DECISION":
            continue
        approved = data["approval"] is not None
        row = rows.setdefault(data["proposal_id"], {
            "seq": body["seq"], "proposal_id": data["proposal_id"], "proposal": data["proposal"], "replayed": None})
        row["original"] = FINAL[data["evaluation"]["decision"]]
        row["original_violations"] = data["evaluation"]["violations"]
        if approved and row["replayed"] != "ESCALATED":
            continue  # The new policy already decided this one, so no approval was needed.
        snap = state.snapshot(data["proposal"], body["at"], data["snapshot"]["quote"], approved)
        verdict = evaluate(data["proposal"], snap, policy, body["at"])
        direct = evaluate(data["proposal"], data["snapshot"], policy, body["at"])
        row.update(replayed=FINAL[verdict["decision"]], violations=verdict["violations"],
                   cascaded=direct["decision"] != verdict["decision"])
        if verdict["decision"] == ALLOW:
            state.apply(effects(data["proposal"], snap), body["at"])
    results = list(rows.values())
    for row in results:
        row["changed"] = row["original"] != row["replayed"]
    changed = [r for r in results if r["changed"]]
    return {"decisions": results, "changed": len(changed),
            "first_divergence_seq": changed[0]["seq"] if changed else None,
            "policy_diff": policy_diff(active, policy),
            "final_balances": {k: v["balance_minor"] for k, v in state.accounts.items()}}
