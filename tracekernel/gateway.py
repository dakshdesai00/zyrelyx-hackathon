"""Execution gateway: the only code that moves (simulated) money.

One READ COMMITTED transaction locks the tenant's chain head, builds a snapshot,
evaluates policy, applies effects and appends the audit record. BLOCK and
ESCALATE commit too, so every rejection is audited.
"""
from datetime import datetime
from uuid import uuid4

from psycopg import Cursor
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from .audit import append, lock_head
from .canonical import doc_hash, format_ts
from .db import gateway_tx
from .models import Policy, Proposal
from .policy import ALLOW, ESCALATE, corridor, effects, evaluate

STATUS = {"ALLOW": "EXECUTED", "BLOCK": "BLOCKED", "ESCALATE": "ESCALATED"}


class Conflict(Exception):
    """The request contradicts recorded state (HTTP 409)."""


def _account(cur: Cursor, tenant: str, account_id: str | None) -> dict | None:
    row = account_id and cur.execute(
        "SELECT currency, status, balance_minor::text, floor_minor::text FROM accounts "
        "WHERE tenant_id = %s AND id = %s", (tenant, account_id)).fetchone()
    return row or None


def build_snapshot(cur: Cursor, tenant: str, proposal: dict, as_of: datetime, approved: bool) -> dict:
    bene = invoice = quote = None
    if proposal["beneficiary_id"]:
        bene = cur.execute("SELECT currency, status, mandate_fingerprint FROM beneficiaries "
                           "WHERE tenant_id = %s AND id = %s", (tenant, proposal["beneficiary_id"])).fetchone()
    if proposal["invoice_id"]:
        invoice = cur.execute("SELECT beneficiary_id, amount_minor::text, currency, remit_fingerprint, status "
                              "FROM invoices WHERE tenant_id = %s AND id = %s",
                              (tenant, proposal["invoice_id"])).fetchone()
    if proposal["quote_id"]:
        quote = cur.execute("SELECT sell, buy, rate, reference_rate, quoted_at FROM fx_quotes "
                            "WHERE tenant_id = %s AND id = %s", (tenant, proposal["quote_id"])).fetchone()
        if quote:
            quote["quoted_at"] = format_ts(quote["quoted_at"])
    rate = cur.execute("SELECT rate FROM usd_rates WHERE tenant_id = %s AND currency = %s",
                       (tenant, proposal["currency"])).fetchone()["rate"]
    snapshot = {"source": _account(cur, tenant, proposal["source_account_id"]),
                "destination": _account(cur, tenant, proposal["destination_account_id"]),
                "beneficiary": bene, "invoice": invoice, "quote": quote, "usd_rate": rate, "approved": approved}
    snapshot["exposure"] = cur.execute(
        """SELECT coalesce(sum(usd_minor) FILTER (WHERE today AND corridor = %(lane)s), 0)::text
                    AS corridor_daily_usd_minor,
                  coalesce(sum(usd_minor) FILTER (WHERE today AND counterparty = %(party)s), 0)::text
                    AS counterparty_daily_usd_minor,
                  coalesce(sum(usd_minor) FILTER (WHERE at > %(at)s - interval '24 hours'), 0)::text
                    AS rolling_24h_usd_minor
           FROM (SELECT *, at >= date_trunc('day', %(at)s, 'UTC') AS today FROM exposure_entries
                 WHERE tenant_id = %(tenant)s AND at > %(at)s - interval '24 hours') recent""",
        {"tenant": tenant, "lane": corridor(proposal, snapshot), "party": proposal["beneficiary_id"],
         "at": as_of}).fetchone()
    return snapshot


def _apply(cur: Cursor, tenant: str, proposal_id: str, receipt: dict, at: datetime) -> None:
    for line, posting in enumerate(receipt["postings"]):
        cur.execute("INSERT INTO journal_entries VALUES (%s,%s,%s,%s,%s,%s)",
                    (tenant, proposal_id, line, posting["account"], posting["currency"],
                     int(posting["delta_minor"])))
        if ":" not in posting["account"]:
            cur.execute("UPDATE accounts SET balance_minor = balance_minor + %s WHERE tenant_id = %s AND id = %s",
                        (int(posting["delta_minor"]), tenant, posting["account"]))
    if receipt["exposure"]:
        e = receipt["exposure"]
        cur.execute("INSERT INTO exposure_entries VALUES (%s,%s,%s,%s,%s,%s)",
                    (tenant, proposal_id, e["corridor"], e["counterparty"], int(e["usd_minor"]), at))
    if receipt["settles_invoice"]:
        cur.execute("INSERT INTO settlements VALUES (%s,%s,%s)", (tenant, receipt["settles_invoice"], proposal_id))
        cur.execute("UPDATE invoices SET status = 'SETTLED' WHERE tenant_id = %s AND id = %s",
                    (tenant, receipt["settles_invoice"]))


def _decide(cur: Cursor, tenant: str, head: dict, now: datetime, row: dict, approval: dict | None) -> dict:
    proposal, proposal_id = row["body"], row["id"]
    policy = cur.execute("SELECT version, hash, body FROM policies WHERE tenant_id = %s AND active",
                         (tenant,)).fetchone()
    snapshot = build_snapshot(cur, tenant, proposal, now, approval is not None)
    verdict = evaluate(proposal, snapshot, policy["body"], format_ts(now))
    receipt = effects(proposal, snapshot) if verdict["decision"] == ALLOW else None
    if receipt:
        _apply(cur, tenant, proposal_id, receipt, now)
    record = append(cur, tenant, head, now, "DECISION", {
        "proposal_id": proposal_id, "idempotency_key": row["idempotency_key"], "run_id": row["run_id"],
        "proposal": proposal, "proposal_hash": row["payload_hash"], "snapshot": snapshot,
        "policy_version": policy["version"], "policy_hash": policy["hash"], "evaluation": verdict,
        "receipt": receipt, "approval": approval}, proposal_id)
    response = {"decision_id": f"{tenant}:{record['seq']}", "proposal_id": proposal_id,
                "decision": verdict["decision"], "status": STATUS[verdict["decision"]],
                "violations": verdict["violations"], "rules": verdict["rules"], "timestamp": format_ts(now),
                "proposal_hash": row["payload_hash"], "policy_version": policy["version"],
                "policy_hash": policy["hash"], "receipt": receipt, "audit": record}
    cur.execute("UPDATE proposals SET status = %s, response = %s WHERE tenant_id = %s AND id = %s",
                (response["status"], Jsonb(response), tenant, proposal_id))
    return response


def submit(pool: ConnectionPool, tenant: str, proposal: Proposal) -> dict:
    body = proposal.document()
    digest = doc_hash(body)
    with gateway_tx(pool) as cur:
        head, now = lock_head(cur, tenant)
        existing = cur.execute("SELECT payload_hash, response FROM proposals WHERE tenant_id = %s "
                               "AND idempotency_key = %s", (tenant, proposal.idempotency_key)).fetchone()
        if existing:
            if existing["payload_hash"] != digest:
                raise Conflict("idempotency key was already used for a different proposal")
            return {**existing["response"], "idempotent_replay": True}
        row = {"id": f"prop_{uuid4().hex[:16]}", "idempotency_key": proposal.idempotency_key,
               "run_id": proposal.run_id, "payload_hash": digest, "body": body}
        cur.execute("INSERT INTO proposals (tenant_id, id, idempotency_key, payload_hash, body, run_id, status) "
                    "VALUES (%s,%s,%s,%s,%s,%s,'PENDING')",
                    (tenant, row["id"], row["idempotency_key"], digest, Jsonb(body), row["run_id"]))
        response = _decide(cur, tenant, head, now, row, None)
        if response["decision"] == ESCALATE:
            cur.execute("INSERT INTO approvals (tenant_id, proposal_id, payload_hash) VALUES (%s,%s,%s)",
                        (tenant, row["id"], digest))
        return {**response, "idempotent_replay": False}


def find_by_key(pool: ConnectionPool, tenant: str, key: str) -> dict | None:
    """Execution-state check used by recovering workflows before they submit again."""
    with gateway_tx(pool) as cur:
        row = cur.execute("SELECT response FROM proposals WHERE tenant_id = %s AND idempotency_key = %s",
                          (tenant, key)).fetchone()
    return row and row["response"]


def decide_approval(pool: ConnectionPool, tenant: str, proposal_id: str, *, approve: bool, approver: str,
                    note: str, proposal_hash: str, policy_hash: str) -> dict:
    """Apply a human decision bound to exactly what the approver reviewed."""
    with gateway_tx(pool) as cur:
        head, now = lock_head(cur, tenant)
        row = cur.execute(
            "SELECT p.id, p.idempotency_key, p.run_id, p.payload_hash, p.body, a.status, a.payload_hash AS bound "
            "FROM approvals a JOIN proposals p ON p.tenant_id = a.tenant_id AND p.id = a.proposal_id "
            "WHERE a.tenant_id = %s AND a.proposal_id = %s", (tenant, proposal_id)).fetchone()
        if row is None:
            raise LookupError("no approval request for this proposal")
        if row["status"] != "PENDING":
            raise Conflict(f"already {row['status'].lower()}")
        active = cur.execute("SELECT hash FROM policies WHERE tenant_id = %s AND active", (tenant,)).fetchone()
        if not (proposal_hash == row["payload_hash"] == row["bound"] == doc_hash(row["body"])):
            raise Conflict("proposal differs from the one reviewed")
        if policy_hash != active["hash"]:
            raise Conflict("policy changed since review; review again")
        cur.execute("UPDATE approvals SET status = %s, decided_by = %s, note = %s "
                    "WHERE tenant_id = %s AND proposal_id = %s",
                    ("APPROVED" if approve else "REJECTED", approver, note, tenant, proposal_id))
        approval = {"approver": approver, "note": note, "proposal_hash": proposal_hash}
        if approve:
            return _decide(cur, tenant, head, now, row, approval)
        record = append(cur, tenant, head, now, "APPROVAL_REJECTED",
                        {"proposal_id": proposal_id, **approval}, proposal_id)
        cur.execute("UPDATE proposals SET status = 'REJECTED' WHERE tenant_id = %s AND id = %s",
                    (tenant, proposal_id))
        return {"proposal_id": proposal_id, "status": "REJECTED", "audit": record}


def activate_policy(pool: ConnectionPool, tenant: str, policy: Policy) -> dict:
    body = policy.document()
    with gateway_tx(pool) as cur:
        head, now = lock_head(cur, tenant)
        version = cur.execute("SELECT max(version) + 1 AS v FROM policies WHERE tenant_id = %s",
                              (tenant,)).fetchone()["v"]
        cur.execute("UPDATE policies SET active = false WHERE tenant_id = %s AND active", (tenant,))
        cur.execute("INSERT INTO policies VALUES (%s,%s,%s,%s,true)", (tenant, version, doc_hash(body), Jsonb(body)))
        record = append(cur, tenant, head, now, "POLICY_ACTIVATED", {"version": version, "policy": body})
    return {"version": version, "hash": doc_hash(body), "audit": record}
