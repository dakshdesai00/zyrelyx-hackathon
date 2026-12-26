"""Create the schema once: python -m tracekernel.migrate"""
import os

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver

from .db import SCHEMA, make_checkpoint_pool


def migrate(url: str, checkpoint_url: str) -> bool:
    with psycopg.connect(url, prepare_threshold=None) as conn:
        fresh = conn.execute("SELECT to_regclass('tk.tenants') IS NULL").fetchone()[0]
        if fresh:
            conn.execute(SCHEMA.read_text())
    with make_checkpoint_pool(checkpoint_url, 1) as pool:
        PostgresSaver(pool).setup()
    return fresh


if __name__ == "__main__":
    target = os.environ["TK_DATABASE_URL"]
    created = migrate(target, os.environ.get("TK_CHECKPOINT_URL") or target)
    print("schema created" if created else "schema already present")
