"""Advisory lock keys, all in one namespace (two-integer form), and store locks.

Advisory locks are per database, so independent Weaver databases on one
server never contend.
"""

import psycopg

from weaver.db.conn import Conn

NAMESPACE = 0x57454156  # "WEAV"
MIGRATIONS = 1
SCHEDULER = 2
# Session lock held by the one worker process of a database.
WORKER = 3
# Lane locks use (LANE_NAMESPACE, hashtext(lane)).
LANE_NAMESPACE = NAMESPACE + 1
# Stage-run locks use (STAGE_NAMESPACE, hashtext(source_id)).
STAGE_NAMESPACE = NAMESPACE + 2
# Store write locks use (STORE_NAMESPACE, hashtext(store name)); see weaver.db.store.
STORE_NAMESPACE = NAMESPACE + 3


class StoreBusy(psycopg.errors.LockNotAvailable):
    """A store lock was not granted within the lock timeout (retry later).

    A ``psycopg.OperationalError``: callers that treat an unavailable
    database as temporary (web 503, loop retries) handle it the same way.
    """


def lock(conn: Conn, name: str, *, timeout: float | None = None) -> None:
    """Take the named store lock for the rest of the current transaction.

    With ``timeout`` (seconds), wait at most that long and raise ``StoreBusy``;
    the transaction's own ``lock_timeout`` is restored afterwards.
    """
    if not name:
        raise ValueError("store lock name is empty")
    previous = None
    if timeout is not None:
        row = conn.execute(
            "SELECT current_setting('lock_timeout') AS previous,"
            " set_config('lock_timeout', %s, true)",
            (f"{max(1, round(timeout * 1000))}ms",),
        ).fetchone()
        assert row is not None
        previous = str(row["previous"])
    try:
        conn.execute(
            "SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
            (STORE_NAMESPACE, name),
        )
    except psycopg.errors.LockNotAvailable as error:
        raise StoreBusy(f"store lock busy: {name}") from error
    if previous is not None:
        conn.execute("SELECT set_config('lock_timeout', %s, true)", (previous,))
