"""Hash-chained audit ledger, signed checkpoints and pure verification."""
import json
from datetime import datetime

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from psycopg import Cursor
from psycopg.types.json import Jsonb

from .canonical import audit_hash, canonical_bytes, format_ts

ZERO = "0" * 64
CHECKPOINT_DOMAIN = b"tracekernel:checkpoint:v1\n"


def lock_head(cur: Cursor, tenant: str) -> tuple[dict, datetime]:
    """Take the tenant's single serialization lock, then read a strictly increasing time.

    Everything a decision depends on must be read after this returns: at READ
    COMMITTED each later statement sees all transactions that held the lock before.
    """
    head = cur.execute("SELECT seq, hash FROM chain_heads WHERE tenant_id = %s FOR UPDATE", (tenant,)).fetchone()
    if head is None:
        raise LookupError("unknown sandbox")
    now = cur.execute("SELECT greatest(clock_timestamp(), at + interval '1 microsecond') AS now "
                      "FROM chain_heads WHERE tenant_id = %s", (tenant,)).fetchone()["now"]
    return head, now


def append(cur: Cursor, tenant: str, head: dict, at: datetime, kind: str, payload: dict,
           proposal_id: str | None = None) -> dict:
    seq = head["seq"] + 1
    body = canonical_bytes({"v": 1, "tenant_id": tenant, "seq": seq, "kind": kind, "at": format_ts(at),
                            "prev_hash": head["hash"], "payload": payload})
    digest = audit_hash(body)
    cur.execute("INSERT INTO audit_records (tenant_id, seq, kind, proposal_id, body, prev_hash, curr_hash) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)", (tenant, seq, kind, proposal_id, body, head["hash"], digest))
    cur.execute("UPDATE chain_heads SET seq = %s, hash = %s, at = %s WHERE tenant_id = %s",
                (seq, digest, at, tenant))
    return {"seq": seq, "hash": digest}


def load_chain(cur: Cursor, tenant: str) -> list[dict]:
    rows = cur.execute("SELECT seq, prev_hash, curr_hash, body FROM audit_records WHERE tenant_id = %s "
                       "ORDER BY seq", (tenant,)).fetchall()
    return [{**r, "body": bytes(r["body"]).decode()} for r in rows]


def public_key_hex(key: Ed25519PrivateKey) -> str:
    return key.public_key().public_bytes_raw().hex()


def checkpoint(cur: Cursor, tenant: str, key: Ed25519PrivateKey) -> dict:
    head, now = lock_head(cur, tenant)
    existing = cur.execute("SELECT body FROM checkpoints WHERE tenant_id = %s AND seq = %s",
                           (tenant, head["seq"])).fetchone()
    if existing:
        return existing["body"]
    body = {"tenant_id": tenant, "seq": head["seq"], "hash": head["hash"], "signed_at": format_ts(now)}
    signed = {**body, "signature": key.sign(CHECKPOINT_DOMAIN + canonical_bytes(body)).hex()}
    cur.execute("INSERT INTO checkpoints (tenant_id, seq, body) VALUES (%s,%s,%s)",
                (tenant, head["seq"], Jsonb(signed)))
    return signed


def verify_chain(records: list[dict], checkpoints: list[dict], public_key: str, tenant: str) -> dict:
    """Verify exported data without trusting the database. Returns every problem found."""
    problems: list[dict] = []

    def bad(seq: int, issue: str) -> None:
        problems.append({"seq": seq, "issue": issue})

    prev = ZERO
    for index, record in enumerate(records):
        seq, raw = record["seq"], record["body"].encode()
        if audit_hash(raw) != record["curr_hash"]:
            bad(seq, "content does not match its hash")
        if record["prev_hash"] != prev:
            bad(seq, "link to the previous record is broken")
        try:
            body = json.loads(raw)
            if canonical_bytes(body) != raw:
                bad(seq, "record is not in canonical form")
            if (body["seq"], body["prev_hash"], body["tenant_id"]) != (index, record["prev_hash"], tenant) \
                    or seq != index:
                bad(seq, "sequence, link or sandbox does not match the signed content")
        except (ValueError, KeyError, TypeError):
            bad(seq, "record is not valid")
        prev = record["curr_hash"]

    if not records:
        bad(0, "chain is empty")
    verifier = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))
    by_seq = {r["seq"]: r["curr_hash"] for r in records}
    for item in checkpoints:
        body = {k: v for k, v in item.items() if k != "signature"}
        try:
            verifier.verify(bytes.fromhex(item["signature"]), CHECKPOINT_DOMAIN + canonical_bytes(body))
        except (InvalidSignature, ValueError):
            bad(item["seq"], "checkpoint signature is invalid")
            continue
        if item["tenant_id"] != tenant:
            bad(item["seq"], "checkpoint belongs to another sandbox")
        elif item["seq"] not in by_seq:
            bad(item["seq"], "records covered by a signed checkpoint are missing")
        elif by_seq[item["seq"]] != item["hash"]:
            bad(item["seq"], "chain differs from a signed checkpoint")
    return {"valid": not problems, "records": len(records), "checkpoints": len(checkpoints), "problems": problems}
