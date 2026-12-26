import psycopg

from tracekernel.db import gateway_tx, make_pool


def test_pool_replaces_connections_that_died_while_idle(url):
    with make_pool(url, max_size=1) as pool:
        with gateway_tx(pool) as cur:
            pid = cur.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"]
        with psycopg.connect(url, autocommit=True) as admin:
            admin.execute("SELECT pg_terminate_backend(%s, 2000)", (pid,))
        with gateway_tx(pool) as cur:
            assert cur.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"] != pid
