"""Every command that needs state opens one pool and refuses unusable databases.

A missing ``[database] url`` exits 78 naming only the field. An unreachable
server, a schema that does not match this code, or per-file SQLite state that
was never imported exits 1 before any store is built, without printing the URL
or its password. A new install (no old files) or an imported area starts.
State that is rebuilt rather than imported (runtime ledger, pipeline
progress) never blocks a start. Each command chooses its pool size and how
long the server lets a transaction sit idle before ending its session; by
default the pool has four connections and the server's own limit applies.
"""

import logging
from types import SimpleNamespace

import pytest
import typer
from typer.testing import CliRunner

from weaver.app import cli
from weaver.db.cli import open_database
from weaver.db.legacy import ARCHIVE_LEGACY_FILES, LEGACY_FILES, mark_imported

from ..mobile.helpers import write_config

SECRET_URL = "postgresql://weaver:secret-pw@127.0.0.1:9/weaver"


def settings(url, state_root):
    archive_root = state_root / "archive"
    archive_root.mkdir(exist_ok=True)
    return SimpleNamespace(
        database=SimpleNamespace(url=url),
        state_root=state_root,
        archive_root=archive_root,
    )


def refused(url, state_root, capsys, log=None):
    with (
        pytest.raises(typer.Exit) as exit_info,
        open_database(settings(url, state_root), log=log),
    ):
        pytest.fail("a refused database must not be opened")
    return exit_info.value.exit_code, capsys.readouterr().err


def test_missing_url_names_only_the_field(tmp_path, capsys):
    code, err = refused(None, tmp_path, capsys)
    assert code == 78
    assert "database.url: not configured" in err


def test_unreachable_server_never_prints_the_url(tmp_path, capsys, caplog):
    log = logging.getLogger("weaver.runtime")
    with caplog.at_level(logging.ERROR, logger="weaver.runtime"):
        code, err = refused(SECRET_URL, tmp_path, capsys, log)
    assert code == 1
    assert "database unavailable" in err and "database unavailable" in caplog.text
    for text in (err, caplog.text):
        assert "secret-pw" not in text and "127.0.0.1" not in text


def test_pending_migrations_are_refused(empty_database_url, tmp_path, capsys):
    code, err = refused(empty_database_url, tmp_path, capsys)
    assert code == 1
    assert "weaver db migrate" in err


def test_unknown_migration_asks_for_the_matching_release(
    database, database_url, tmp_path, capsys
):
    with database.connection() as db:
        db.execute(
            "INSERT INTO schema_migration (version, name, checksum, applied_at)"
            " VALUES (9999, 'future', 'x', now())"
        )
    code, err = refused(database_url, tmp_path, capsys)
    assert code == 1
    assert "does not match this code" in err and "weaver db migrate" not in err


def test_migrated_database_without_old_files_is_opened_and_closed(
    database_url, tmp_path
):
    with open_database(settings(database_url, tmp_path)) as database:
        with database.connection() as conn:
            assert conn.execute("SELECT 1 AS one").fetchone() == {"one": 1}
    assert database.pool.closed


@pytest.mark.parametrize("area", sorted(LEGACY_FILES))
def test_unimported_sqlite_state_is_refused_naming_the_file(
    database_url, tmp_path, capsys, area
):
    (tmp_path / LEGACY_FILES[area]).write_bytes(b"old state")
    code, err = refused(database_url, tmp_path, capsys)
    assert code == 1
    assert LEGACY_FILES[area] in err and "import" in err


@pytest.mark.parametrize("area", sorted(ARCHIVE_LEGACY_FILES))
def test_unimported_archive_index_is_refused_naming_the_file(
    database_url, tmp_path, capsys, area
):
    (tmp_path / "archive" / ARCHIVE_LEGACY_FILES[area]).parent.mkdir(exist_ok=True)
    (tmp_path / "archive" / ARCHIVE_LEGACY_FILES[area]).write_bytes(b"old index")
    code, err = refused(database_url, tmp_path, capsys)
    assert code == 1
    assert str(tmp_path / "archive" / ARCHIVE_LEGACY_FILES[area]) in err


@pytest.mark.parametrize(
    "name",
    [
        "runtime.sqlite3",
        "pipeline.sqlite3",
        "wiki-queries.sqlite3",
        "reextract.sqlite3",
    ],
)
def test_rebuilt_state_files_never_block_a_start(database_url, tmp_path, name):
    (tmp_path / name).write_bytes(b"old progress")
    with open_database(settings(database_url, tmp_path)) as opened:
        assert not opened.pool.closed


def test_refused_server_writes_nothing(database, tmp_path, monkeypatch):
    write_config(tmp_path)
    state_root = tmp_path / "state"
    (state_root / "mobile.sqlite3").write_bytes(b"old phone pairing")
    monkeypatch.setenv("WEAVER_DATABASE_URL", database.url)
    config = str(tmp_path / "config.toml")

    result = CliRunner().invoke(cli, ["mobile", "status", "--config", config])

    assert result.exit_code == 1 and "mobile.sqlite3" in result.output
    with database.connection() as db:
        assert db.execute("SELECT count(*) AS n FROM mobile_meta").fetchone() == {
            "n": 0
        }


def test_imported_area_starts_even_with_its_old_file(database, tmp_path, db_clock):
    (tmp_path / "mobile.sqlite3").write_bytes(b"kept as a backup")
    with database.uow() as uow:
        mark_imported(uow.conn, "mobile", at=db_clock())

    with open_database(settings(database.url, tmp_path)) as opened:
        assert not opened.pool.closed


def idle_limit(database):
    with database.connection() as conn:
        row = conn.execute("SHOW idle_in_transaction_session_timeout").fetchone()
    return row["idle_in_transaction_session_timeout"]


def test_a_command_chooses_its_pool_size_and_idle_transaction_limit(
    database_url, tmp_path
):
    with open_database(
        settings(database_url, tmp_path), max_size=8, idle_in_transaction_timeout=60
    ) as opened:
        assert opened.pool.max_size == 8
        assert idle_limit(opened) == "1min"

    with open_database(settings(database_url, tmp_path)) as default:
        assert default.pool.max_size == 4
        assert idle_limit(default) == "0"


def test_a_transaction_left_idle_past_the_limit_ends_its_session(
    database_url, db_clock
):
    import time

    import psycopg

    from weaver.db.database import Database

    with Database(
        database_url, clock=db_clock, max_size=1, idle_in_transaction_timeout=0.2
    ) as db:
        with pytest.raises(psycopg.errors.IdleInTransactionSessionTimeout):
            with db.uow() as uow:
                uow.conn.execute("SELECT 1")
                time.sleep(0.6)
                uow.conn.execute("SELECT 1")
        # The pool replaces the ended connection.
        with db.uow() as uow:
            assert uow.conn.execute("SELECT 1 AS one").fetchone() == {"one": 1}
