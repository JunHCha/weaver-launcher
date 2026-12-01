"""`weaver sources retry` makes failed Sources unfinished so the worker processes
them again.

Selection reads where each Source stands from its stage rows and jobs
(``SourceStates``): ``--status failed`` is a final failure (a ``failed`` row
and no unfinished job), ``retry`` a job queued again after a failed attempt,
``waiting_llm`` a job held for the LLM gate or the policy. Preview writes
nothing. Apply needs a stopped worker (and no older `weaver run`) and
confirmation, never resets a done Source or one with a review package, and
resets every selected Source in one transaction without deleting any stage
row: a new ``interpret`` attempt waits, and the worker's repair then queues
exactly those Sources, in archive arrival order. Stage rows, jobs, the archive
index and review packages are synthetic PostgreSQL rows.
"""

import json
from types import SimpleNamespace

import psycopg
import pytest
from typer.testing import CliRunner

from weaver.app import cli
from weaver.archive import ArchiveStore
from weaver.config import load_config
from weaver.instance_lock import EXIT_ALREADY_RUNNING, InstanceLock
from weaver.runtime.source_retry import reset_targets, select_targets
from weaver.tracking.sources import SourceStates
from weaver.tracking.stages import StageRuns
from weaver.work.reconcile import RECONCILE, reconcile
from weaver.work.sources import INTERPRET, SUMMARIZE

from .work.helpers import job_for, jobs


def archive_row(database, source_id, source_json):
    with database.connection() as conn:
        conn.execute(
            "INSERT INTO archive_source (source_id, sha256, payload_ref, channel,"
            " source_json) VALUES (%s, %s, 'unused', 'share_text', %s)",
            (source_id, source_id, source_json),
        )


def set_source_json(database, source_id, source_json):
    with database.connection() as conn:
        conn.execute(
            "UPDATE archive_source SET source_json=%s WHERE source_id=%s",
            (source_json, source_id),
        )


def record(database, source_id, state, error="RateLimited"):
    """The stage rows and job the worker leaves for a Source in ``state``."""
    with database.uow() as uow:
        stages = StageRuns(uow.conn, uow.clock)
        stages.start(source_id, "summarize")
        if state == "done":
            stages.done(source_id, "summarize")
            return
        if state == "waiting_llm":
            stages.held(source_id, "summarize", code=error)
        else:
            stages.failed(source_id, "summarize", code=error)
        if state == "failed":
            return
        job = uow.jobs.enqueue(
            SUMMARIZE, source_id=source_id, dedupe_key=f"summarize:{source_id}"
        )
        uow.conn.execute(
            "UPDATE job SET attempts = 3, state = %s, hold_reason = %s WHERE id = %s",
            (
                "held" if state == "waiting_llm" else "queued",
                "gate" if state == "waiting_llm" else None,
                job.id,
            ),
        )


def runs(database, source_id):
    with database.uow() as uow:
        found = StageRuns(uow.conn, uow.clock).for_source(source_id)
    return [(run.stage, run.attempt, run.state) for run in found]


@pytest.fixture
def data(tmp_path, database, monkeypatch):
    monkeypatch.setenv("WEAVER_DATABASE_URL", database.url)
    config = tmp_path / "config.toml"
    config.write_text(
        "\n".join(
            f'{key}_root = "{key}"' for key in ("archive", "vault", "state", "log")
        )
    )
    settings = load_config(config, init_directories=True)
    archive = ArchiveStore(database, settings.archive_root)
    for i in range(40):
        sid = f"src_{i:03}"
        archive_row(
            database,
            sid,
            json.dumps(
                {
                    "source_id": sid,
                    "captured_at": f"2026-11-{i // 10 + 24:02}T00:00:00Z",
                }
            ),
        )
        if i < 39:
            record(database, sid, "done" if i == 38 else "failed")
    package_row(database, json.dumps({"source_id": "src_037"}))
    return config, settings, archive, SourceStates(database)


def package_row(database, package):
    """A review package row exactly as stored (possibly damaged)."""
    with database.connection() as conn:
        conn.execute(
            "INSERT INTO summary_package (id, revision, package, script)"
            " SELECT 'pkg_' || (count(*) + 1), 1, %s, '' FROM summary_package",
            (package,),
        )


def tables(database):
    with database.connection() as conn:
        return [
            conn.execute(f"SELECT * FROM {table} ORDER BY {order}").fetchall()
            for table, order in (
                ("pipeline_stage_run", "id"),
                ("job", "id"),
                ("archive_source", 'source_id COLLATE "C"'),
                ("summary_package", "row_id"),
            )
        ]


def stage_rows(database):
    with database.connection() as conn:
        row = conn.execute("SELECT count(*) AS n FROM pipeline_stage_run").fetchone()
    return row["n"]


def processing(states):
    return sorted(s for s, v in states.all().items() if v.state == "processing")


def invoke(data, *args, input=None):
    return CliRunner().invoke(
        cli, ["sources", "retry", "--config", str(data[0]), *args], input=input
    )


def test_preview_filters_limit_and_no_writes(data, database):
    _, settings, _, states = data
    before = tables(database)
    result = invoke(data, "--limit", "10", "--error-class", "RateLimited")
    assert result.exit_code == 0, result.output
    assert "Eligible Sources: 10 (limit: 10)" in result.output
    assert "RateLimited: 10" in result.output
    assert "src_009" in result.output and "src_010" not in result.output
    assert before == tables(database)
    assert states.counts() == {"done": 1, "failed": 38}
    result = invoke(
        data, "--since", "2026-11-25T00:00:00Z", "--until", "2026-11-26T00:00:00Z"
    )
    assert "Eligible Sources: 10" in result.output
    result = invoke(data, "--source-id", "src_012", "--source-id", "src_018")
    assert "Eligible Sources: 2" in result.output
    assert "Eligible Sources: 0" in invoke(data, "--status", "done").output
    assert "Eligible Sources: 0" in invoke(data, "--error-class", "Other").output


def test_apply_requires_confirmation_excludes_protected_and_keeps_stage_rows(
    data, database
):
    _, _, _, states = data
    assert invoke(data, "--apply", input="n\n").exit_code != 0
    assert invoke(data, "--apply").exit_code != 0
    assert states.counts() == {"done": 1, "failed": 38}
    before = stage_rows(database)
    result = invoke(data, "--apply", input="y\n")
    assert result.exit_code == 0, result.output
    assert "Reset 37 Sources" in result.output
    # Each reset Source has a new interpret attempt waiting; nothing deleted.
    assert states.counts() == {"done": 1, "failed": 1, "processing": 37}
    assert stage_rows(database) == before + 37
    assert runs(database, "src_000") == [
        ("interpret", 1, "waiting"),
        ("summarize", 1, "failed"),
    ]


def test_lock_refuses_apply_but_allows_preview(data):
    with InstanceLock(data[1].state_root / "weaver.lock"):
        result = invoke(data, "--apply", input="y\n")
        assert result.exit_code == EXIT_ALREADY_RUNNING
        assert "stop the Weaver worker" in result.output
        assert "Reset these Sources" not in result.output
        assert invoke(data).exit_code == 0
    assert data[3].counts() == {"done": 1, "failed": 38}


def test_apply_reselects_targets_after_acquiring_lock(data, database, monkeypatch):
    states = data[3]
    assert "Eligible Sources: 37" in invoke(data).output
    acquire = InstanceLock.__enter__

    def change_then_acquire(lock):
        # The server finishes a Source just before it stops.
        record(database, "src_000", "done")
        return acquire(lock)

    monkeypatch.setattr(InstanceLock, "__enter__", change_then_acquire)
    result = invoke(data, "--apply", input="y\n")
    assert result.exit_code == 0, result.output
    assert "Eligible Sources: 36" in result.output
    assert "src_000" not in result.output
    assert states.counts() == {"done": 2, "failed": 1, "processing": 36}


def test_preview_of_stopped_server_creates_no_files(data):
    _, settings, _, _ = data

    def files():
        return {
            path: path.read_bytes()
            for root in (settings.state_root, settings.archive_root)
            for path in root.rglob("*")
            if path.is_file()
        }

    before = files()
    result = invoke(data)
    assert "Eligible Sources: 37" in result.output, result.output
    assert files() == before


@pytest.mark.parametrize("raw", ["not json", "{}", "[]", '{"source_id": []}'])
def test_damaged_package_row_is_counted_and_skipped(data, raw, database):
    package_row(database, raw)
    result = invoke(data)
    assert result.exit_code == 0, result.output
    assert "Unreadable package rows: 1 skipped (rowid 2)" in result.output
    assert "Eligible Sources: 37" in result.output


def test_apply_refuses_unreadable_package_rows_unless_allowed(data, database):
    _, settings, _, states = data
    package_row(database, "not json")
    result = invoke(data, "--apply", input="y\n")
    assert result.exit_code == 1, result.output
    assert "Unreadable package rows: 1 skipped" in result.output
    assert "refusing to apply" in result.output
    assert "Reset these Sources" not in result.output
    assert states.counts() == {"done": 1, "failed": 38}
    result = invoke(data, "--apply", "--allow-unreadable-packages", input="y\n")
    assert result.exit_code == 0, result.output
    assert "Reset 37 Sources" in result.output
    assert states.counts() == {"done": 1, "failed": 1, "processing": 37}


def test_preview_explains_each_excluded_source_id(data, database):
    record(database, "src_001", "waiting_llm")
    record(database, "src_002", "failed", error="Other")
    record(database, "src_ghost", "failed")
    set_source_json(database, "src_003", "{}")
    expected = {
        "src_typo": "no processing record",
        "src_039": "no processing record",
        "src_038": "done",
        "src_037": "has a review package",
        "src_001": "status is waiting_llm, not failed",
        "src_002": "error class is Other, not RateLimited",
        "src_ghost": "not in archive index",
        "src_003": "unreadable archive row",
        "src_030": "captured_at outside --since/--until",
        "src_005": "over --limit",
    }
    args = [arg for sid in ["src_004", *expected] for arg in ("--source-id", sid)]
    result = invoke(
        data,
        *args,
        "--error-class",
        "RateLimited",
        "--until",
        "2026-11-27T00:00:00Z",
        "--limit",
        "1",
    )
    assert result.exit_code == 0, result.output
    assert "Eligible Sources: 1 " in result.output
    for sid, reason in expected.items():
        assert f"Excluded {sid}: {reason}\n" in result.output
    assert "Excluded src_004" not in result.output


@pytest.mark.parametrize("status", ["retry", "waiting_llm"])
def test_a_source_still_queued_or_held_starts_its_job_over(data, database, status):
    record(database, "src_039", status)
    assert data[3].of(["src_039"])["src_039"].state == status
    result = invoke(
        data, "--status", status, "--source-id", "src_039", "--apply", input="y\n"
    )
    assert result.exit_code == 0, result.output
    assert "Reset 1 Sources" in result.output
    [job] = jobs(database, SUMMARIZE)
    assert (job["state"], job["hold_reason"], job["attempts"]) == ("queued", None, 0)
    # No new interpret attempt: its own job carries the Source on.
    assert [stage for stage, _, _ in runs(database, "src_039")] == ["summarize"]


def test_preview_while_the_server_runs_sees_its_committed_progress(data, database):
    states = data[3]
    with InstanceLock(data[1].state_root / "weaver.lock"):
        record(database, "src_000", "failed", error="Other")
        result = invoke(data, "--error-class", "Other")
        assert result.exit_code == 0, result.output
        assert "Eligible Sources: 1" in result.output
    result = invoke(data, "--apply", "--limit", "10", input="y\n")
    assert result.exit_code == 0, result.output
    assert processing(states) == [f"src_{i:03}" for i in range(10)]


def test_limit_follows_arrival_order_not_captured_at(data, database):
    set_source_json(
        database, "src_000", json.dumps({"captured_at": "2026-12-31T00:00:00Z"})
    )
    targets = select_targets(database, limit=2)
    assert [t.source_id for t in targets] == ["src_000", "src_001"]


@pytest.mark.parametrize(
    "raw",
    ["not json", "{}", "[]", '{"captured_at": "2026-11-24T00:00:00"}'],
)
def test_damaged_archive_row_does_not_block_other_targets(data, database, raw):
    set_source_json(database, "src_000", raw)
    result = invoke(data, "--apply", "--limit", "2", input="y\n")
    assert result.exit_code == 0, result.output
    assert "Skipped unreadable archive row: src_000" in result.output
    assert processing(data[3]) == ["src_001", "src_002"]


def test_reset_transaction_rolls_back_all_targets(data, database):
    _, settings, _, states = data
    targets = select_targets(database)
    with database.connection() as conn:
        conn.execute(
            "CREATE FUNCTION reject_reset() RETURNS trigger LANGUAGE plpgsql AS"
            " $$ BEGIN RAISE EXCEPTION 'test'; END $$"
        )
        conn.execute(
            "CREATE TRIGGER reject_reset BEFORE INSERT ON pipeline_stage_run"
            " FOR EACH ROW WHEN (NEW.source_id = 'src_010')"
            " EXECUTE FUNCTION reject_reset()"
        )
    before = tables(database)
    with InstanceLock(settings.state_root / "weaver.lock"):
        with pytest.raises(psycopg.errors.RaiseException):
            reset_targets(database, targets)
    assert states.counts() == {"done": 1, "failed": 38}
    assert tables(database) == before


@pytest.mark.parametrize(
    "args",
    [
        ("--limit", "0"),
        ("--status", "unknown"),
        ("--since", "2026-11-24"),
        ("--since", "2026-11-26T00:00:00Z", "--until", "2026-11-25T00:00:00Z"),
    ],
)
def test_invalid_filters(data, args):
    assert invoke(data, *args).exit_code != 0


def test_only_the_reset_sources_are_queued_again_in_arrival_order(database, data):
    _, settings, _, _ = data
    targets = select_targets(database, source_ids=("src_004", "src_002"))
    with InstanceLock(settings.state_root / "weaver.lock"):
        assert reset_targets(database, targets) == 2
    commit = reconcile(SimpleNamespace())(job_for(RECONCILE, "-"))  # type: ignore[arg-type]
    with database.uow() as uow:
        commit(uow)
    queued = [job["source_id"] for job in jobs(database, INTERPRET)]
    # The other failed Sources stay final; the done Source and the one with a
    # package are not queued. src_039 was never processed: it is queued too.
    assert queued == ["src_002", "src_004", "src_039"]
