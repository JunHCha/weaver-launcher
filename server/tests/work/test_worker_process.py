"""One worker per database runs the Source work; offline commands wait for it.

A worker start repairs what a dead worker left (Spinner attempts left
running, LLM call records left pending past the longest call) before claiming
anything, and queues the pipeline repair. A worker that dies mid-job leaves
the job to the next worker once its heartbeat is stale. A second worker on
the same database refuses to start, and so do the offline commands that
change what the worker works on (``sources retry/reprocess --apply``,
``reextract --apply``, ``wiki-rebind``, ``db import-sqlite``) while a worker
or an older release's ``weaver run`` is up. ``weaver status`` reads the
worker, the gate, the jobs and the Sources from the database without ever
taking the worker lock (a worker starting meanwhile is never refused), and
``--json`` prints it as one object.
"""

import json
from datetime import timedelta
from pathlib import Path

import pytest
from server.tests.work.helpers import advance, gate, jobs, rig, send
from typer.testing import CliRunner

from weaver.app import cli
from weaver.instance_lock import (
    AlreadyRunning,
    InstanceLock,
    WorkerRunning,
    server_stopped,
)
from weaver.jobs.worker import WorkerAlreadyRunning, WorkerLock
from weaver.llm.ledger import Ledger
from weaver.work.reconcile import RECONCILE
from weaver.work.status import status_report, worker_running


def test_a_second_worker_lock_is_refused(database):
    with WorkerLock(database.url):
        with pytest.raises(WorkerAlreadyRunning):
            WorkerLock(database.url).acquire()
        assert worker_running(database)
    assert not worker_running(database)


def test_offline_commands_refuse_while_a_worker_or_an_old_server_runs(
    database, tmp_path
):
    with WorkerLock(database.url):
        with pytest.raises(WorkerRunning), server_stopped(tmp_path, database.url):
            pass
    with InstanceLock(tmp_path / "weaver.lock"):  # an older release's `run`
        with pytest.raises(AlreadyRunning), server_stopped(tmp_path, database.url):
            pass
    with server_stopped(tmp_path, database.url):
        # Held meanwhile: no worker can start under an offline command.
        with pytest.raises(WorkerAlreadyRunning):
            WorkerLock(database.url).acquire()


def write_cli_config(tmp_path: Path, url: str) -> Path:
    roots = ("archive_root", "vault_root", "state_root", "log_root")
    for key in roots:
        (tmp_path / key).mkdir(exist_ok=True)
    path = tmp_path / "config.toml"
    path.write_text(
        "\n".join(f'{key} = "{key}"' for key in roots)
        + f'\n[database]\nurl = "{url}"\n'
    )
    return path


@pytest.mark.parametrize(
    "args",
    [
        ["sources", "retry", "--apply"],
        ["sources", "reprocess", "--apply"],
        ["wiki-rebind", "--backup", "BACKUP", "--yes"],
        ["reextract", "--apply", "--plan", "PLAN", "--yes"],
    ],
)
def test_offline_cli_commands_exit_while_the_worker_runs(database, tmp_path, args):
    config = write_cli_config(tmp_path, database.url)
    paths = {"BACKUP": tmp_path / "backup", "PLAN": tmp_path / "plan.json"}
    args = [str(paths[a]) if a in paths else a for a in args]
    (tmp_path / "plan.json").write_text("{}")
    with WorkerLock(database.url):
        result = CliRunner().invoke(cli, [*args, "--config", str(config)])
    assert result.exit_code in (1, 3), result.output
    assert "worker" in result.output


def test_import_refuses_while_a_worker_runs(database, tmp_path):
    from weaver.db.importer import import_sqlite

    lines: list[str] = []
    (tmp_path / "state").mkdir()
    (tmp_path / "archive").mkdir()
    with WorkerLock(database.url):
        code = import_sqlite(
            database.url,
            tmp_path / "state",
            tmp_path / "archive",
            echo=lines.append,
        )
    assert code == 1
    assert any("worker runs on this database" in line for line in lines)


def test_a_worker_start_repairs_what_a_dead_worker_left(database, tmp_path):
    from weaver.tracking.llm import LlmCall, LlmCalls

    with database.uow() as uow:
        uow.conn.execute(
            "INSERT INTO spinner_attempt (source_id, version, attempt, stage, status)"
            " VALUES ('src', 'v', 1, 'parse', 'running')"
        )
        old = LlmCalls(uow.conn).start(
            LlmCall("loom.summary", "claude_cli", "pending", uow.clock())
        )
    advance(database, timedelta(hours=5).total_seconds())
    config, server, llm = rig(database, tmp_path)
    with database.connection() as conn:
        attempt = conn.execute("SELECT status FROM spinner_attempt").fetchone()
        call = conn.execute("SELECT outcome FROM llm_call WHERE id = %s", (old,))
        outcome = call.fetchone()["outcome"]
    assert attempt["status"] == "interrupted"
    assert outcome == "abandoned"
    assert [job["kind"] for job in jobs(database, RECONCILE)] == [RECONCILE]


def test_a_younger_pending_call_is_left_to_its_live_process(database, tmp_path):
    from weaver.tracking.llm import LlmCall, LlmCalls

    with database.uow() as uow:
        young = LlmCalls(uow.conn).start(
            LlmCall("loom.summary", "claude_cli", "pending", uow.clock())
        )
    rig(database, tmp_path)
    assert Ledger(database).records()[0]["status"] == "pending"
    assert young


def test_status_reports_the_worker_gate_and_jobs_from_the_database(
    database, tmp_path, monkeypatch
):
    import subprocess

    from weaver.runtime import launchd

    monkeypatch.setattr(  # no real launchctl: every agent reads as not loaded
        launchd,
        "run_launchctl",
        lambda args: subprocess.CompletedProcess(args, 113, "", ""),
    )
    config, server, llm = rig(database, tmp_path)
    send(config, database)
    with database.uow() as uow:
        from weaver.tracking.llm import LlmGate

        LlmGate(uow.conn, uow.clock).close(
            "usage_limited", resume_at=uow.clock() + timedelta(hours=1)
        )
    server.drain()
    report = status_report(database)
    assert report["worker"] == "not running"
    assert report["llm_gate"]["state"] == "closed"
    assert report["llm_gate"]["reason"] == "usage_limited"
    assert report["jobs"]["queued"] >= 1  # the summary waits for the gate
    with WorkerLock(database.url):
        assert status_report(database)["worker"] == "running"
    (tmp_path / "cli").mkdir()
    path = write_cli_config(tmp_path / "cli", database.url)
    result = CliRunner().invoke(cli, ["status", "--config", str(path)])
    assert result.exit_code == 0, result.output
    output = result.output
    printed = json.loads(output[output.index("{") : output.rindex("}") + 1])
    assert printed["llm_gate"]["reason"] == "usage_limited"
    assert "weaver-worker.log" in result.output
    assert "launchd worker: not loaded" in result.output
    assert gate(database)["state"] == "closed"


class _WorkerStartsBetweenStatements:
    """A status read's connection: after each of its statements, a worker
    starts (and stops) on the same database, as one may at any moment."""

    def __init__(self, conn, url, started):
        self._conn, self._url, self._started = conn, url, started

    def execute(self, *args, **kwargs):
        cursor = self._conn.execute(*args, **kwargs)
        with WorkerLock(self._url):  # refused (WorkerAlreadyRunning) if held
            self._started.append(True)
        return cursor

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_status_never_takes_the_worker_lock(database, monkeypatch):
    from contextlib import contextmanager

    started: list[bool] = []
    real = type(database).connection

    @contextmanager
    def watched(self):
        with real(self) as conn:
            yield _WorkerStartsBetweenStatements(conn, database.url, started)

    monkeypatch.setattr(type(database), "connection", watched)
    report = status_report(database)
    assert report["worker"] == "not running"
    assert len(started) >= 1  # every start during the read was accepted


def test_status_json_is_one_object_for_the_control_panel(
    database, tmp_path, monkeypatch
):
    import subprocess

    from weaver.runtime import launchd

    monkeypatch.setattr(
        launchd,
        "run_launchctl",
        lambda args: subprocess.CompletedProcess(args, 113, "", ""),
    )
    path = write_cli_config(tmp_path, database.url)
    with WorkerLock(database.url):
        result = CliRunner().invoke(cli, ["status", "--json", "--config", str(path)])
    assert result.exit_code == 0, result.output
    printed = json.loads(result.output)
    assert set(printed) == {
        "launchd",
        "database",
        "database_error",
        "report",
        "logs",
        "wiki_home",
    }
    assert printed["launchd"] == dict.fromkeys(launchd.PROCESSES, "not loaded")
    assert (printed["database"], printed["database_error"]) == ("ok", None)
    assert printed["report"]["worker"] == "running"
    assert printed["report"]["sources"] == {}
    assert printed["logs"]["worker"].endswith("weaver-worker.log")


def test_capture_staging_is_collected_by_its_daily_job(database, tmp_path):
    config, server, llm = rig(database, tmp_path)
    staging = config.state_root / "mobile" / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    stale = staging / "cap_01ARZ3NDEKTSV4RRFFQ69G5FAV.bin"
    stale.write_bytes(b"x")
    import os

    os.utime(stale, (0, 0))
    with database.uow() as uow:
        uow.jobs.enqueue("capture.staging_gc")
    server.drain()
    assert not stale.exists()


def test_status_warns_when_the_gate_is_overdue_or_the_scheduler_is_quiet(
    database, tmp_path
):
    from weaver.tracking.llm import LlmGate

    config, server, llm = rig(database, tmp_path)
    report = status_report(database)
    assert report["scheduler_last_run"] is None
    assert any("scheduler has never" in w for w in report["warnings"])
    server.scheduler.tick()
    report = status_report(database)
    assert report["scheduler_last_run"] is not None
    assert report["warnings"] == []
    with database.uow() as uow:
        LlmGate(uow.conn, uow.clock).close(
            "rate_limited", resume_at=uow.clock() + timedelta(minutes=5)
        )
    assert status_report(database)["llm_gate"]["resume_due"] is False
    advance(database, timedelta(minutes=20).total_seconds())
    report = status_report(database)
    assert report["llm_gate"]["resume_due"] is True
    assert any("probe is overdue" in w for w in report["warnings"])
    assert any("scheduler registered no scheduled job" in w for w in report["warnings"])


def test_a_worker_refuses_to_start_beside_an_old_weaver_run(database, tmp_path):
    config = write_cli_config(tmp_path, database.url)
    with InstanceLock(tmp_path / "state_root" / "weaver.lock"):
        result = CliRunner().invoke(cli, ["worker", "--config", str(config)])
    assert result.exit_code == 3, result.output
    assert "weaver.lock" in result.output
    assert not worker_running(database)  # the worker lock was let go
