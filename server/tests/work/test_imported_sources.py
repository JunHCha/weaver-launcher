"""An old server's finished Sources are never processed again after the switch.

The switch-over imports the old SQLite state into an empty database
(``weaver db import-sqlite``). Every Source the old server finished (``done``)
or gave up on (``failed``) arrives as its final ``summarize`` stage row, and
every decided review as its ``review``/``approve``/``fabric`` rows. The first
worker start (start-up repair, then the scheduler and the worker until idle)
then registers no ``source.*`` job and makes no LLM call, while the phone's
progress items continue above the revisions the phones keep. The data is
synthetic, at the size of the server in use: 94 Sources (93 done, 1 failed),
89 of them approved, on a real PostgreSQL.
"""

import json
from datetime import UTC, datetime

from server.tests.db.legacy_sqlite import (
    SHARE_SHA,
    SHARE_SOURCE,
    WEBEX_SHA,
    WEBEX_SOURCE,
    LegacyServer,
    source_json,
)
from server.tests.harness.loop import manifest, start, write_config
from server.tests.work.helpers import ScriptedLlm, advance, jobs, open_policy

from weaver.db.importer import import_sqlite
from weaver.runtime.progress import PipelineJournal
from weaver.schema import Receipt
from weaver.tracking.sources import SourceStates
from weaver.tracking.stages import StageRuns
from weaver.work.assemble import Plugins

NOW = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)
SOURCES = 94
APPROVED = 89
APPLIED_AT = "2026-11-20T01:00:00+00:00"


def source_ids() -> list[str]:
    """The base layout's two Sources and 92 more, in archive arrival order."""
    return [SHARE_SOURCE, WEBEX_SOURCE] + [
        f"src_01JRS{n:021d}" for n in range(SOURCES - 2)
    ]


def real_sized(legacy: LegacyServer) -> LegacyServer:
    """The old server in use: its archive, runtime ledger and reviews."""
    ids = source_ids()
    shas = {SHARE_SOURCE: SHARE_SHA, WEBEX_SOURCE: WEBEX_SHA}
    for name in ("index.sqlite3", "runtime.sqlite3", "summary.sqlite3"):
        root = legacy.archive if name == "index.sqlite3" else legacy.state
        (root / name).unlink()
    # No Threads: the Fabric was never read by these checks.
    (legacy.state / "fabric.sqlite3").unlink()
    legacy.write(
        "fabric.sqlite3", {"fabric_meta": [{"key": "epoch", "value": "fab_legacy"}]}
    )
    sources, captures = [], []
    for n, sid in enumerate(ids):
        sha = shas.get(sid, f"{n:064x}")
        channel = "webex" if sid == WEBEX_SOURCE else "share_text"
        sources.append(
            {
                "source_id": sid,
                "sha256": sha,
                "payload_ref": f"payloads/{sha[:2]}/{sha}.txt",
                "source_json": source_json(sid, channel, sha),
            }
        )
        captures.append(
            {
                "seq": n + 1,
                "capture_id": "cap_" + sid[4:],
                "source_id": sid,
                "sha256": sha,
                "manifest_json": manifest(
                    "cap_" + sid[4:], b"synthetic", channel=channel
                ).model_dump_json(),
                "receipt_json": Receipt(
                    schema_version=1,
                    capture_id="cap_" + sid[4:],
                    source_id=sid,
                    sha256=sha,
                    received_at=datetime(2026, 11, 1, tzinfo=UTC),
                ).model_dump_json(),
                "capture_host": "phone",
            }
        )
    legacy.write("index.sqlite3", {"sources": sources, "captures": captures})
    legacy.write(
        "runtime.sqlite3",
        {
            "sources": [
                {
                    "source_id": sid,
                    "status": "failed" if n == SOURCES - 1 else "done",
                    "error_class": "SpinnerError" if n == SOURCES - 1 else None,
                    "updated_at": "2026-11-10T00:00:00+00:00",
                }
                for n, sid in enumerate(ids)
            ]
        },
    )
    # Every done Source has its package, so the reconcile's package guard alone
    # would also keep them; the stage rule's done branch is pinned without a
    # package by test_source_states (parametrized) and test_source_chain
    # (imported_final). The failed Source has none and rests on the rule alone.
    packages, reviews = [], []
    for n, sid in enumerate(ids[: SOURCES - 1]):
        package_id = f"pkg_{n:03}"
        packages.append(
            {
                "id": package_id,
                "revision": 1,
                "package": json.dumps(
                    {
                        "schema_version": 2,
                        "package_id": package_id,
                        "source_id": sid,
                        "revision": 1,
                        "draft_body": "합성 요약",
                        "questions": [],
                        "stage": "검토",
                        "stage_times": {"검토": "2026-11-10T00:00:00Z"},
                    }
                ),
                "script": "{}",
            }
        )
        if n < APPROVED:
            reviews.append(
                {
                    "id": package_id,
                    "revision": 1,
                    "verdict": json.dumps(
                        {
                            "schema_version": 2,
                            "package_id": package_id,
                            "revision": 1,
                            "action": "reject" if n == 0 else "approve",
                            "answers": [],
                            "edited_body": None,
                            "feedback": None,
                        }
                    ),
                    "prepared": json.dumps({"applied_at": APPLIED_AT}),
                    "stage": "APPLIED",
                }
            )
    legacy.write("summary.sqlite3", {"packages": packages, "reviews": reviews})
    return legacy


def test_the_first_worker_start_after_the_import_registers_and_calls_nothing(
    database, database_url, tmp_path
):
    legacy = real_sized(LegacyServer(tmp_path).build())
    lines: list[str] = []
    code = import_sqlite(
        database_url,
        legacy.state,
        legacy.archive,
        echo=lines.append,
        clock=lambda: NOW,
    )
    assert code == 0, "\n".join(lines)
    report = "\n".join(lines)
    assert "runtime.sqlite3:sources -> pipeline_stage_run[summarize]: 94 / 94" in report
    for stage in ("review", "approve", "fabric"):
        assert (
            f"summary.sqlite3:reviews+packages -> pipeline_stage_run[{stage}]: 89 / 89"
            in report
        )
    states = SourceStates(database)
    assert states.counts() == {"done": 93, "failed": 1}
    with database.uow() as uow:
        summary = StageRuns(uow.conn, uow.clock).summary()
    assert {stage: summary[stage]["done"] for stage in summary} == {
        "collect": 0,
        "interpret": 0,
        "summarize": 93,
        "review": 89,
        "approve": 89,
        "fabric": 89,
        "wiki": 0,
    }
    assert summary["summarize"]["failed"] == 1

    config = write_config(legacy.root, '\n[llm]\nbackend = "anthropic"\n')
    llm = ScriptedLlm(database)
    # The worker's first start (start-up repair), the scheduler's first tick
    # and every ready job, then the five-minute repair once more.
    server = start(config, database, Plugins(client=llm, policy=open_policy()))
    server.tick()
    advance(database, 600)
    server.tick()
    assert [job for job in jobs(database) if job["kind"].startswith("source.")] == []
    assert llm.calls == []
    assert states.counts() == {"done": 93, "failed": 1}
    # The phone's items continue above the revision it keeps (4, floor 2).
    assert PipelineJournal(database).get(SHARE_SOURCE).revision > 4


def test_decided_reviews_become_stage_rows_with_only_the_times_they_recorded(
    database, database_url, tmp_path
):
    legacy = real_sized(LegacyServer(tmp_path).build())
    assert (
        import_sqlite(
            database_url,
            legacy.state,
            legacy.archive,
            echo=lambda _: None,
            clock=lambda: NOW,
        )
        == 0
    )
    with database.connection() as conn:
        rows = conn.execute(
            "SELECT stage, attempt, state, started_at, finished_at, updated_at,"
            " error_code, job_id FROM pipeline_stage_run WHERE source_id = %s"
            " ORDER BY stage",
            (SHARE_SOURCE,),
        ).fetchall()
    applied = datetime.fromisoformat(APPLIED_AT)
    imported = datetime.fromisoformat("2026-11-10T00:00:00+00:00")
    # A rejection closes the same stages as an approval; the old review kept
    # when it was applied, not when it was received.
    assert [tuple(row.values()) for row in rows] == [
        ("approve", 1, "done", None, applied, applied, None, None),
        ("fabric", 1, "done", None, applied, applied, None, None),
        ("review", 1, "done", None, None, applied, None, None),
        ("summarize", 1, "done", None, imported, imported, None, None),
    ]
    failed = source_ids()[-1]
    with database.connection() as conn:
        [row] = conn.execute(
            "SELECT stage, state, error_code FROM pipeline_stage_run"
            " WHERE source_id = %s",
            (failed,),
        ).fetchall()
    assert tuple(row.values()) == ("summarize", "failed", "SpinnerError")
