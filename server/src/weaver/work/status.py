"""``weaver status``: what the database says about the running server.

Whether a worker holds the database's worker lock, the LLM gate, job counts
by state (held jobs by reason), the latest failed jobs (kind, Source and
error type only, never a message) and the legacy per-Source counts.

``warnings`` names what needs a look: a gate still closed after its
``resume_at`` (its probe is overdue), and a scheduler that registered no
scheduled job for ``SCHEDULER_STALE`` (``pipeline.reconcile`` is registered
every 5 minutes, so a live scheduler is never that quiet) or never did.
"""

from datetime import timedelta
from typing import Any

from weaver.db import locks
from weaver.db.database import Database
from weaver.runtime.ledger import RuntimeLedger
from weaver.tracking.llm import LlmGate

RECENT_FAILURES = 10
#: Three reconcile intervals without any scheduled registration.
SCHEDULER_STALE = timedelta(minutes=15)
#: A closed gate's probe normally runs within a minute of ``resume_at``.
GATE_OVERDUE = timedelta(minutes=2)


def worker_running(database: Database) -> bool:
    """Whether a worker holds the worker lock (tried and released at once)."""
    with database.connection() as conn:
        row = conn.execute(
            "SELECT pg_try_advisory_lock(%s, %s) AS free",
            (locks.NAMESPACE, locks.WORKER),
        ).fetchone()
        assert row is not None
        if row["free"]:
            conn.execute(
                "SELECT pg_advisory_unlock(%s, %s)", (locks.NAMESPACE, locks.WORKER)
            )
            return False
    return True


def status_report(database: Database) -> dict[str, Any]:
    running = worker_running(database)
    with database.connection() as conn:
        gate = LlmGate(conn, database.clock).status()
        counts = conn.execute(
            "SELECT state, coalesce(hold_reason, '') AS reason, count(*) AS n"
            " FROM job WHERE state IN ('queued', 'running', 'held')"
            " GROUP BY state, hold_reason ORDER BY state, reason"
        ).fetchall()
        failed = conn.execute(
            "SELECT id, kind, source_id, last_error, finished_at FROM job"
            " WHERE state = 'failed' ORDER BY finished_at DESC NULLS LAST, id DESC"
            " LIMIT %s",
            (RECENT_FAILURES,),
        ).fetchall()
        scheduled = conn.execute(
            "SELECT max(last_enqueued_at) AS at FROM schedule"
        ).fetchone()
    now = database.clock()
    scheduler_at = scheduled["at"] if scheduled is not None else None
    warnings: list[str] = []
    if (
        gate.state == "closed"
        and gate.resume_at is not None
        and now - gate.resume_at > GATE_OVERDUE
    ):
        warnings.append(
            "llm gate closed past resume_at: its probe is overdue"
            " (is the worker or the scheduler running?)"
        )
    if scheduler_at is None:
        warnings.append("scheduler has never registered a scheduled job")
    elif now - scheduler_at > SCHEDULER_STALE:
        warnings.append(
            "scheduler registered no scheduled job since "
            + scheduler_at.isoformat()
            + " (is it running?)"
        )
    jobs: dict[str, Any] = {"queued": 0, "running": 0, "held": {}}
    for row in counts:
        if row["state"] == "held":
            jobs["held"][row["reason"] or "unknown"] = int(row["n"])
        else:
            jobs[row["state"]] = int(row["n"])
    return {
        "worker": "running" if running else "not running",
        "llm_gate": {
            "state": gate.state,
            "reason": gate.reason,
            "resume_at": gate.resume_at.isoformat() if gate.resume_at else None,
            # Closed although resume_at passed: waiting for its probe.
            "resume_due": gate.state == "closed"
            and gate.resume_at is not None
            and gate.resume_at <= now,
        },
        "scheduler_last_run": scheduler_at.isoformat() if scheduler_at else None,
        "jobs": jobs,
        "recent_failures": [
            {
                "job": int(row["id"]),
                "kind": row["kind"],
                "source_id": row["source_id"],
                "error": (row["last_error"] or "").split(":", 1)[0] or None,
                "finished_at": row["finished_at"].isoformat()
                if row["finished_at"]
                else None,
            }
            for row in failed
        ],
        "sources": RuntimeLedger(database).counts(),
        "warnings": warnings,
    }
