"""Every command that needs state opens one pool and refuses unusable databases.

A missing ``[database] url`` exits 78 naming only the field. An unreachable
server or a schema with pending migrations exits 1 without printing the URL or
its password, and nothing is opened.
"""

from types import SimpleNamespace

import pytest
import typer

from weaver.db.cli import open_database

SECRET_URL = "postgresql://weaver:secret-pw@127.0.0.1:9/weaver?connect_timeout=2"


def settings(url):
    return SimpleNamespace(database=SimpleNamespace(url=url))


def refused(url, capsys):
    with pytest.raises(typer.Exit) as exit_info, open_database(settings(url)):
        pytest.fail("a refused database must not be opened")
    return exit_info.value.exit_code, capsys.readouterr().err


def test_missing_url_names_only_the_field(capsys):
    code, err = refused(None, capsys)
    assert code == 78
    assert "database.url: not configured" in err


def test_unreachable_server_never_prints_the_url(capsys):
    code, err = refused(SECRET_URL, capsys)
    assert code == 1
    assert "database unavailable" in err
    assert "secret-pw" not in err and "127.0.0.1" not in err


def test_pending_migrations_are_refused(empty_database_url, capsys):
    code, err = refused(empty_database_url, capsys)
    assert code == 1
    assert "weaver db migrate" in err


def test_migrated_database_is_opened_and_closed(database_url):
    with open_database(settings(database_url)) as database:
        with database.connection() as conn:
            assert conn.execute("SELECT 1 AS one").fetchone() == {"one": 1}
    assert database.pool.closed
