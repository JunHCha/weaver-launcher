"""``weaver db``: apply and inspect PostgreSQL schema migrations (Typer)."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Annotated

import typer

if TYPE_CHECKING:
    import logging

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


CONNECT_TIMEOUT_SECONDS = 10  # matches the pool's wait in Database


def _connection_error(error: Exception) -> typer.Exit:
    # libpq messages can echo host or user names, never the password; keep
    # output to the error class like other commands.
    typer.echo(f"Error: database unavailable ({type(error).__name__})", err=True)
    return typer.Exit(code=1)


def _refuse(message: str, log: "logging.Logger | None") -> typer.Exit:
    typer.echo(f"Error: {message}", err=True)
    if log is not None:
        log.error("%s", message)
    return typer.Exit(code=1)


def _with_connect_timeout(url: str) -> str:
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    params = conninfo_to_dict(url)
    params.setdefault("connect_timeout", CONNECT_TIMEOUT_SECONDS)
    return make_conninfo("", **params)


@contextmanager
def open_database(
    settings: "ServerConfig",
    *,
    log: "logging.Logger | None" = None,
    max_size: int = 4,
    idle_in_transaction_timeout: float | None = None,
) -> Iterator["Database"]:
    """The process's one connection pool, closed when the command ends.

    ``max_size`` and ``idle_in_transaction_timeout`` (seconds) are the
    calling process's pool size and idle-transaction limit (see ``Database``).

    Exits 1 before any store is built when the server is unreachable, the
    schema does not match this code, or ``state_root`` (or ``archive_root``)
    still holds per-file SQLite state that was never imported. Messages (also sent to ``log``)
    carry only error classes and file paths, never the URL.
    """
    import psycopg
    import psycopg_pool

    from weaver.db.database import Database
    from weaver.db.legacy import unimported
    from weaver.db.migrate import status

    url = _with_connect_timeout(configured_url(settings))
    try:
        states = {row.state for row in status(url)}
        if states & {"changed", "unknown"}:
            raise _refuse(
                "database schema does not match this code (changed or unknown "
                "migrations); run `weaver db status` and use the matching release",
                log,
            )
        if "pending" in states:
            raise _refuse(
                "database schema is not current; run `weaver db migrate`", log
            )
        database = Database(
            url,
            max_size=max_size,
            idle_in_transaction_timeout=idle_in_transaction_timeout,
        )
    except (psycopg.Error, psycopg_pool.PoolTimeout) as error:
        if log is not None:
            log.error("database unavailable (%s)", type(error).__name__)
        raise _connection_error(error) from None
    with database:
        with database.connection() as conn:
            missing = unimported(conn, settings.state_root, settings.archive_root)
        if missing:
            names = ", ".join(str(path) for path in missing)
            raise _refuse(
                f"state not imported into PostgreSQL: {names}; run the import "
                "command first (nothing was started or written)",
                log,
            )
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


@db_cli.command("import-sqlite")
def import_sqlite_command(
    config: ConfigOption = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run", help="Copy and verify in a transaction, then roll it back."
        ),
    ] = False,
    web_port: Annotated[
        int,
        typer.Option(
            "--web-port", min=1, max=65535, help="Port the old `web` UI used."
        ),
    ] = 8765,
    archive_copied_from: Annotated[
        str | None,
        typer.Option(
            "--archive-copied-from",
            help=(
                "Rehearsal only, never for the real switch-over: declare that "
                "archive_root is a copy of the archive at PATH (the dictionary's "
                "recorded binding must name PATH; PATH itself is not read)."
            ),
        ),
    ] = None,
) -> None:
    """Import the old per-file SQLite state once (server stopped).

    Reads state_root and archive_root read-only, writes every area in one
    transaction and commits only after the rows and the stores' reads match.
    Refuses while an old listener (phone API, web UI) still answers.
    """
    from weaver.app import _load
    from weaver.db.importer import import_sqlite

    settings = _load(config)
    url = _with_connect_timeout(configured_url(settings))
    code = import_sqlite(
        url,
        settings.state_root,
        settings.archive_root,
        dry_run=dry_run,
        echo=typer.echo,
        probes=old_listeners(settings, web_port),
        archive_copied_from=archive_copied_from,
    )
    if code:
        raise typer.Exit(code=code)


def _probe_host(bind: str) -> str:
    """Connect to a wildcard listener over loopback, else to its address."""
    if bind in ("", "0.0.0.0"):
        return "127.0.0.1"
    if bind == "::":
        return "::1"
    return bind


def old_listeners(settings: "ServerConfig", web_port: int) -> list[tuple[str, int]]:
    """Where the old state-writing servers listened: phone API and web UI."""
    probes = [("127.0.0.1", web_port)]
    if settings.mobile.bind is not None:
        probes.append((_probe_host(settings.mobile.bind), settings.mobile.port))
    return probes
