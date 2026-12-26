import os

import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from psycopg import sql

from tracekernel.audit import load_chain
from tracekernel.db import SCHEMA, gateway_tx, make_pool
from tracekernel.models import Proposal
from tracekernel.seed import INVOICES, account_ref, create_sandbox

ADMIN = os.environ.get("TK_TEST_ADMIN_URL", "postgresql://localhost/postgres")


@pytest.fixture(scope="session")
def url():
    """A throwaway database per process, so test files can run in parallel."""
    name = f"tk_test_{os.getpid()}"
    with psycopg.connect(ADMIN, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    target = psycopg.conninfo.make_conninfo(ADMIN, dbname=name)
    try:
        # Roles are cluster-wide and advisory locks are per database, so lock in the shared admin database.
        with psycopg.connect(ADMIN) as guard, psycopg.connect(target) as conn:
            guard.execute("SELECT pg_advisory_xact_lock(7201)")
            conn.execute(SCHEMA.read_text())
            conn.commit()
        yield target
    finally:
        with psycopg.connect(ADMIN, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture(scope="session")
def pool(url):
    with make_pool(url, max_size=16) as p:
        yield p


@pytest.fixture
def tenant(pool):
    return create_sandbox(pool)


@pytest.fixture(scope="session")
def key():
    return Ed25519PrivateKey.generate()


@pytest.fixture
def chain(pool):
    def load(tenant):
        with gateway_tx(pool) as cur:
            return load_chain(cur, tenant)
    return load


def pay(invoice: str, key: str | None = None, **overrides) -> Proposal:
    _, bene, amount = next(i for i in INVOICES if i[0] == invoice)
    return Proposal(**{"idempotency_key": key or f"pay-{invoice}", "agent_id": "payments", "action": "PAYMENT",
                       "source_account_id": "ops_usd", "beneficiary_id": bene,
                       "destination_fingerprint": account_ref(bene)[0], "amount_minor": amount, "currency": "USD",
                       "invoice_id": invoice, "purpose": f"Pay {invoice}", **overrides})
