"""Canonical JSON (RFC 8785) and domain-separated hashing.

Money and rates travel as strings. Floats are refused outright so that no
value in a hashed document can depend on binary floating point.
"""
import hashlib
from datetime import UTC, datetime
from typing import Any

import rfc8785

AUDIT_DOMAIN = b"tracekernel:audit:v1\n"
DOC_DOMAIN = b"tracekernel:doc:v1\n"


def _check(value: Any, path: str = "$") -> None:
    if value is None or isinstance(value, str | bool | int):
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"non-string key at {path}")
            _check(item, f"{path}.{key}")
        return
    if isinstance(value, list):
        for i, item in enumerate(value):
            _check(item, f"{path}[{i}]")
        return
    raise TypeError(f"{type(value).__name__} is not allowed in a hashed document at {path}")


def canonical_bytes(doc: Any) -> bytes:
    _check(doc)
    return rfc8785.dumps(doc)


def doc_hash(doc: Any) -> str:
    return hashlib.sha256(DOC_DOMAIN + canonical_bytes(doc)).hexdigest()


def audit_hash(body: bytes) -> str:
    return hashlib.sha256(AUDIT_DOMAIN + body).hexdigest()


def format_ts(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_ts(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
