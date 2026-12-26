"""Connections and role-scoped transactions."""
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from psycopg import Cursor
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

SCHEMA = Path(__file__).with_name("schema.sql")


def make_pool(url: str, max_size: int = 8) -> ConnectionPool:
    # prepare_threshold=None: transaction-mode poolers do not support prepared statements.
    return ConnectionPool(url, min_size=0, max_size=max_size, open=True, timeout=15,
                          kwargs={"row_factory": dict_row, "prepare_threshold": None})


def make_checkpoint_pool(url: str, max_size: int = 4) -> ConnectionPool:
    """LangGraph's checkpointer uses pipelining and session state, so it needs a direct or session-mode URL."""
    def configure(conn) -> None:
        conn.execute("SET search_path = tk_graph")

    return ConnectionPool(url, min_size=0, max_size=max_size, open=True, timeout=15, configure=configure,
                          kwargs={"row_factory": dict_row, "autocommit": True, "prepare_threshold": None})


@contextmanager
def gateway_tx(pool: ConnectionPool) -> Iterator[Cursor]:
    with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        cur.execute("SET LOCAL ROLE tk_gateway")
        cur.execute("SET LOCAL search_path = tk")
        yield cur


@contextmanager
def agent_tx(pool: ConnectionPool) -> Iterator[Cursor]:
    with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("SET LOCAL ROLE tk_agent")
        cur.execute("SET LOCAL search_path = tk")
        yield cur
