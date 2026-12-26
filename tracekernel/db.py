"""Connections and role-scoped transactions."""
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from psycopg import Cursor
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

SCHEMA = Path(__file__).with_name("schema.sql")


# Serverless hosts can freeze a process and leave its sockets dead. Test each connection before use, drop idle
# ones early, and bound how long a dead socket can hang.
POOL = {"min_size": 0, "open": True, "timeout": 15, "max_idle": 30, "check": ConnectionPool.check_connection}
SOCKET = {"connect_timeout": 8, "keepalives_idle": 10, "keepalives_interval": 3, "keepalives_count": 3,
          "tcp_user_timeout": 5000}


def make_pool(url: str, max_size: int = 8) -> ConnectionPool:
    # prepare_threshold=None: transaction-mode poolers do not support prepared statements.
    return ConnectionPool(url, max_size=max_size, **POOL,
                          kwargs={"row_factory": dict_row, "prepare_threshold": None, **SOCKET})


def make_checkpoint_pool(url: str, max_size: int = 4) -> ConnectionPool:
    """LangGraph's checkpointer uses pipelining and session state, so it needs a direct or session-mode URL."""
    def configure(conn) -> None:
        conn.execute("SET search_path = tk_graph")

    return ConnectionPool(url, max_size=max_size, configure=configure, **POOL, kwargs={
        "row_factory": dict_row, "autocommit": True, "prepare_threshold": None, **SOCKET})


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
