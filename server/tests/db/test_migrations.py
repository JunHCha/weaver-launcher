"""Schema migrations are applied exactly once, in order, whoever runs them.

Running ``weaver db migrate`` again, or from several processes at the same
time, never applies a migration twice or fails. A migration that fails leaves
no partial schema behind. The command refuses a database whose applied
migrations were edited or that is newer than the code, instead of diverging.
A database still holding the stage-2 LLM ledger rows is refused by the
migration that replaces those tables, so their totals are never lost.
"""

import threading
from pathlib import Path

import psycopg
import pytest
from typer.testing import CliRunner

from weaver.app import cli
from weaver.db.migrate import MigrationError, load_migrations, migrate, status

ROOTS = ("archive_root", "vault_root", "state_root", "log_root")


def _write(directory: Path, name: str, body: str) -> None:
    directory.mkdir(exist_ok=True)
    (directory / name).write_text(body)


def _tables(url: str) -> set[str]:
    with psycopg.connect(url) as conn:
        rows = conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
        ).fetchall()
    return {row[0] for row in rows}


def _config(tmp_path: Path, database: str = "") -> Path:
    for key in ROOTS:
        (tmp_path / key).mkdir()
    path = tmp_path / "config.toml"
    path.write_text(
        "\n".join(f'{key} = "{key}"' for key in ROOTS) + "\n" + database,
    )
    return path


def test_shipped_migrations_create_the_foundation_tables(empty_database_url):
    applied = migrate(empty_database_url)

    assert [m.name for m in applied][0] == "foundation"
    assert {
        "job",
        "outbox_event",
        "schedule",
        "pipeline_stage_run",
        "llm_call",
        "prompt_version",
        "llm_gate",
        "schema_migration",
    } <= _tables(empty_database_url)


def test_rerunning_migrate_applies_nothing(empty_database_url):
    first = migrate(empty_database_url)

    assert first
    assert migrate(empty_database_url) == []
    assert {row.state for row in status(empty_database_url)} == {"applied"}


def test_concurrent_runs_apply_each_migration_once(empty_database_url):
    runners = 4
    barrier = threading.Barrier(runners)
    results: list[int] = []
    errors: list[BaseException] = []

    def run() -> None:
        barrier.wait()
        try:
            results.append(len(migrate(empty_database_url)))
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=run) for _ in range(runners)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert sorted(results) == [0, 0, 0, len(load_migrations())]


def test_status_lists_pending_migrations_before_the_first_run(empty_database_url):
    rows = status(empty_database_url)

    assert rows[0].version == 1
    assert rows[0].name == "foundation"
    assert {row.state for row in rows} == {"pending"}


def test_failed_migration_leaves_no_partial_schema(empty_database_url, tmp_path):
    _write(tmp_path / "m", "0001_first.sql", "CREATE TABLE first_table (x int);")
    _write(
        tmp_path / "m",
        "0002_broken.sql",
        "CREATE TABLE half_done (x int); SELECT no_such_column FROM first_table;",
    )

    with pytest.raises(psycopg.errors.UndefinedColumn):
        migrate(empty_database_url, migrations=load_migrations(tmp_path / "m"))

    assert "half_done" not in _tables(empty_database_url)
    assert [
        (row.version, row.state)
        for row in status(
            empty_database_url, migrations=load_migrations(tmp_path / "m")
        )
    ] == [(1, "applied"), (2, "pending")]


def test_refuses_when_an_applied_migration_was_edited(empty_database_url, tmp_path):
    directory = tmp_path / "m"
    _write(directory, "0001_first.sql", "CREATE TABLE first_table (x int);")
    migrate(empty_database_url, migrations=load_migrations(directory))
    _write(directory, "0001_first.sql", "CREATE TABLE first_table (y int);")
    _write(directory, "0002_second.sql", "CREATE TABLE second_table (x int);")

    with pytest.raises(MigrationError, match="edited"):
        migrate(empty_database_url, migrations=load_migrations(directory))

    assert "second_table" not in _tables(empty_database_url)
    assert [
        row.state
        for row in status(empty_database_url, migrations=load_migrations(directory))
    ] == ["changed", "pending"]


def test_refuses_a_database_newer_than_the_code(empty_database_url, tmp_path):
    newer, older = tmp_path / "newer", tmp_path / "older"
    _write(newer, "0001_first.sql", "CREATE TABLE first_table (x int);")
    _write(newer, "0002_second.sql", "CREATE TABLE second_table (x int);")
    _write(older, "0001_first.sql", "CREATE TABLE first_table (x int);")
    migrate(empty_database_url, migrations=load_migrations(newer))

    with pytest.raises(MigrationError, match="does not know"):
        migrate(empty_database_url, migrations=load_migrations(older))

    assert [
        row.state
        for row in status(empty_database_url, migrations=load_migrations(older))
    ] == ["applied", "unknown"]


def test_rejects_misnamed_and_duplicate_migration_files(tmp_path):
    _write(tmp_path / "bad", "1_first.sql", "SELECT 1;")
    _write(tmp_path / "dup", "0001_a.sql", "SELECT 1;")
    _write(tmp_path / "dup", "0001_b.sql", "SELECT 1;")

    with pytest.raises(MigrationError, match="NNNN_name"):
        load_migrations(tmp_path / "bad")
    with pytest.raises(MigrationError, match="duplicate"):
        load_migrations(tmp_path / "dup")


def test_db_commands_migrate_and_report_the_configured_database(
    empty_database_url, tmp_path, monkeypatch
):
    monkeypatch.delenv("WEAVER_DATABASE_URL", raising=False)
    config = _config(tmp_path, f'[database]\nurl = "{empty_database_url}"\n')
    runner = CliRunner()

    first = runner.invoke(cli, ["db", "migrate", "--config", str(config)])
    again = runner.invoke(cli, ["db", "migrate", "--config", str(config)])
    report = runner.invoke(cli, ["db", "status", "--config", str(config)])

    assert first.exit_code == 0, first.output
    assert "applied 0001_foundation" in first.output
    assert again.exit_code == 0
    assert "Database schema is up to date." in again.output
    assert report.exit_code == 0
    assert report.output.startswith("0001_foundation\tapplied\t")


def test_db_commands_refuse_without_a_configured_database(tmp_path, monkeypatch):
    monkeypatch.delenv("WEAVER_DATABASE_URL", raising=False)
    config = _config(tmp_path)

    result = CliRunner().invoke(cli, ["db", "migrate", "--config", str(config)])

    assert result.exit_code == 78
    assert "database.url: not configured" in result.output


LEDGER_TABLES = (
    "llm_ledger_call",
    "llm_ledger_cli_daily",
    "llm_ledger_cli_timeout",
    "llm_ledger_wiki_pause",
)
OLD_ROWS = {
    "llm_ledger_call": "INSERT INTO llm_ledger_call (id, month, charged_nano, record)"
    " VALUES ('c1', '2026-11', 5, '{}')",
    "llm_ledger_cli_daily": "INSERT INTO llm_ledger_cli_daily VALUES ('2026-11-30', 3)",
    "llm_ledger_cli_timeout": "INSERT INTO llm_ledger_cli_timeout"
    " VALUES ('2026-11-30', 1)",
    "llm_ledger_wiki_pause": "INSERT INTO llm_ledger_wiki_pause VALUES ('2026-11-30')",
}


def _before_llm_calls(url: str) -> None:
    shipped = load_migrations()
    migrate(url, migrations=[m for m in shipped if m.version < 9])


@pytest.mark.parametrize("table", LEDGER_TABLES)
def test_an_old_format_llm_ledger_refuses_the_llm_call_migration(
    empty_database_url, table
):
    _before_llm_calls(empty_database_url)
    with psycopg.connect(empty_database_url, autocommit=True) as conn:
        conn.execute(OLD_ROWS[table])

    with pytest.raises(psycopg.errors.RaiseException, match="previous format"):
        migrate(empty_database_url)

    assert set(LEDGER_TABLES) <= _tables(empty_database_url)
    with psycopg.connect(empty_database_url) as conn:
        columns = {
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_name = 'llm_call'"
            )
        }
    assert "cli_day" not in columns
    assert [r.state for r in status(empty_database_url) if r.version == 9] == [
        "pending"
    ]


def test_an_empty_old_llm_ledger_is_replaced(empty_database_url):
    _before_llm_calls(empty_database_url)

    migrate(empty_database_url)

    assert not set(LEDGER_TABLES) & _tables(empty_database_url)
    assert {row.state for row in status(empty_database_url)} == {"applied"}


def _before_received_reviews(url: str) -> None:
    shipped = load_migrations()
    migrate(url, migrations=[m for m in shipped if m.version < 10])


def _review(url: str, stage: str) -> None:
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO summary_review (id, revision, verdict, prepared, stage)"
            " VALUES ('pkg', 1, '{}', '{}', %s)",
            (stage,),
        )


def test_a_half_applied_review_refuses_the_received_stage_migration(
    empty_database_url,
):
    _before_received_reviews(empty_database_url)
    _review(empty_database_url, "PREPARED")
    with pytest.raises(psycopg.errors.RaiseException, match="PREPARED"):
        migrate(empty_database_url)
    assert [r.state for r in status(empty_database_url) if r.version == 10] == [
        "pending"
    ]


def test_reviews_are_received_or_applied_after_the_migration(empty_database_url):
    _before_received_reviews(empty_database_url)
    _review(empty_database_url, "APPLIED")
    migrate(empty_database_url)
    with pytest.raises(psycopg.errors.CheckViolation):
        with psycopg.connect(empty_database_url, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO summary_review (id, revision, verdict, prepared, stage)"
                " VALUES ('pkg', 2, '{}', '{}', 'PREPARED')"
            )
    _review_received = (
        "INSERT INTO summary_review (id, revision, verdict, prepared, stage)"
        " VALUES ('pkg', 3, '{}', '{}', 'RECEIVED')"
    )
    with psycopg.connect(empty_database_url, autocommit=True) as conn:
        conn.execute(_review_received)


def _before_stage_tracking(url: str) -> None:
    shipped = load_migrations()
    migrate(url, migrations=[m for m in shipped if m.version < 11])


def _rows(url: str, sql: str) -> list[tuple]:
    with psycopg.connect(url) as conn:
        return [tuple(row) for row in conn.execute(sql).fetchall()]


def test_runtime_source_rows_become_final_stage_rows_once(empty_database_url):
    """A database with the old per-Source ledger (development, rehearsals, the
    rows written beside the stages since the job chain) keeps the same final
    Sources: each done/failed row is a summarize attempt unless the newest
    interpret/summarize row already says so; nothing else moves."""
    from weaver.tracking.sources import FINAL_ROW

    url = empty_database_url
    _before_stage_tracking(url)
    t = "'2026-11-10T00:00:00+00:00'"
    with psycopg.connect(url, autocommit=True) as conn:
        for sid, status, error in (
            ("src_done", "done", None),
            ("src_failed", "failed", "SpinnerError"),
            ("src_failed_bare", "failed", None),
            ("src_both", "done", None),  # written beside its stages already
            ("src_both_failed", "failed", "ValueError"),
            ("src_retry", "retry", "TransientError"),
            ("src_waiting", "waiting_llm", "UsageLimited"),
        ):
            conn.execute(
                "INSERT INTO runtime_source (source_id, status, error_class,"
                f" updated_at) VALUES (%s, %s, %s, {t})",
                (sid, status, error),
            )
        conn.execute(
            "INSERT INTO pipeline_stage_run (source_id, stage, attempt, state,"
            " updated_at, error_code) VALUES"
            " ('src_both', 'interpret', 1, 'done', now(), NULL),"
            " ('src_both', 'summarize', 1, 'done', now(), NULL),"
            " ('src_both_failed', 'interpret', 1, 'failed', now(), 'ValueError'),"
            " ('src_failed', 'interpret', 1, 'done', now(), NULL),"
            " ('src_failed', 'summarize', 1, 'waiting', now(), NULL)"
        )
    migrate(url)

    assert "runtime_source" not in _tables(url)
    assert {"runtime_batch_fallback", "runtime_batch_day"} <= _tables(url)
    final = _rows(
        url,
        "SELECT s.source_id FROM (VALUES ('src_done'), ('src_failed'),"
        " ('src_failed_bare'), ('src_both'), ('src_both_failed'), ('src_retry'),"
        " ('src_waiting')) AS s(source_id) WHERE "
        + FINAL_ROW.format(s="s.source_id")
        + " ORDER BY 1",
    )
    assert final == [
        ("src_both",),
        ("src_both_failed",),
        ("src_done",),
        ("src_failed",),
        ("src_failed_bare",),
    ]
    stamp = _rows(url, f"SELECT {t}::timestamptz")[0][0]
    moved = _rows(
        url,
        "SELECT source_id, attempt, state, started_at, finished_at, updated_at,"
        " error_code, job_id FROM pipeline_stage_run WHERE updated_at = "
        + t
        + " ORDER BY source_id",
    )
    assert moved == [
        ("src_done", 1, "done", None, stamp, stamp, None, None),
        ("src_failed", 2, "failed", None, stamp, stamp, "SpinnerError", None),
        ("src_failed_bare", 1, "failed", None, stamp, stamp, "failed", None),
    ]
    # Already final in their stage rows: no second row.
    assert _rows(
        url,
        "SELECT source_id, count(*) FROM pipeline_stage_run"
        " WHERE source_id LIKE 'src_both%' GROUP BY 1 ORDER BY 1",
    ) == [("src_both", 2), ("src_both_failed", 1)]
