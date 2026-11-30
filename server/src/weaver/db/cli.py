"""``weaver db``: apply and inspect PostgreSQL schema migrations (Typer)."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Annotated

import typer

if TYPE_CHECKING:
    from weaver.config import ServerConfig
    from weaver.db.database import Database

db_cli = typer.Typer(
    add_completion=False,
    pretty_exceptions_enable=False,
    help="PostgreSQL schema migrations (ADR-054).",
)
ConfigOption = Annotated[
    str | None, typer.Option("--config", help="TOML file (overrides WEAVER_CONFIG)")
]


def _database_url(config: str | None) -> str:
    from weaver.app import _load

    return configured_url(_load(config))


def configured_url(settings: "ServerConfig") -> str:
    """``[database] url``; exits 78 naming only the field when it is missing."""
    from weaver.app import EX_CONFIG

    if settings.database.url is None:
        typer.echo(
            "Error: invalid configuration: database.url: not configured "
            "(set [database] url or WEAVER_DATABASE_URL)",
            err=True,
        )
        raise typer.Exit(code=EX_CONFIG)
    return settings.database.url


def _connection_error(error: Exception) -> typer.Exit:
    # libpq messages can echo host or user names, never the password; keep
    # output to the error class like other commands.
    typer.echo(f"Error: database unavailable ({type(error).__name__})", err=True)
    return typer.Exit(code=1)


@contextmanager
def open_database(settings: "ServerConfig") -> Iterator["Database"]:
    """The process's one connection pool, closed when the command ends.

    An unreachable server or a schema with pending or unknown migrations
    exits 1; messages carry only the error class, never the URL.
    """
    import psycopg
    import psycopg_pool

    from weaver.db.database import Database
    from weaver.db.migrate import status

    url = configured_url(settings)
    try:
        if any(row.state != "applied" for row in status(url)):
            typer.echo(
                "Error: database schema is not current; run `weaver db migrate`",
                err=True,
            )
            raise typer.Exit(code=1)
        database = Database(url)
    except (psycopg.Error, psycopg_pool.PoolTimeout) as error:
        raise _connection_error(error) from None
    with database:
        yield database


@db_cli.command("migrate")
def migrate_command(config: ConfigOption = None) -> None:
    """Apply pending migrations (safe to run concurrently and repeatedly)."""
    import psycopg

    from weaver.db.migrate import MigrationError, migrate

    url = _database_url(config)
    try:
        applied = migrate(url)
    except MigrationError as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(code=1) from None
    except psycopg.OperationalError as error:
        raise _connection_error(error) from None
    if not applied:
        typer.echo("Database schema is up to date.")
    for migration in applied:
        typer.echo(f"applied {migration.version:04d}_{migration.name}")


@db_cli.command("status")
def status_command(config: ConfigOption = None) -> None:
    """List migrations as applied, pending, changed or unknown."""
    import psycopg

    from weaver.db.migrate import status

    url = _database_url(config)
    try:
        rows = status(url)
    except psycopg.OperationalError as error:
        raise _connection_error(error) from None
    for row in rows:
        when = row.applied_at.isoformat() if row.applied_at else "-"
        typer.echo(f"{row.version:04d}_{row.name}\t{row.state}\t{when}")
    if any(row.state in ("changed", "unknown") for row in rows):
        raise typer.Exit(code=1)
