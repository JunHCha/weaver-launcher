"""Temporary PostgreSQL for tests: one cluster per session, one database per test.

The cluster is created with ``initdb`` in a temporary directory and listens only
on a Unix socket, with durability switched off for speed. A template database
receives every migration once; each test then gets ``CREATE DATABASE ...
TEMPLATE`` (a file copy) and drops it afterwards. When
``WEAVER_TEST_DATABASE_URL`` names an existing server (superuser or CREATEDB
role), that server is used instead and only uniquely named databases are
created and dropped on it.

Server binaries are looked up in ``WEAVER_TEST_PG_BINDIR``, then Homebrew's
``postgresql@17``, then ``PATH``, then ``pg_config --bindir``, then
``/usr/lib/postgresql/*/bin`` (newest first). A missing
installation is a test failure with instructions, never a silent skip.
"""

import atexit
import glob
import os
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlsplit

import psycopg
from psycopg import sql

TEST_DATABASE_URL_ENV = "WEAVER_TEST_DATABASE_URL"
TEST_BINDIR_ENV = "WEAVER_TEST_PG_BINDIR"
HOMEBREW_BIN = Path("/opt/homebrew/opt/postgresql@17/bin")
MISSING = (
    "PostgreSQL server binaries (initdb, pg_ctl) were not found. Install them "
    "(macOS: brew install postgresql@17; Ubuntu: apt install postgresql) or set "
    f"{TEST_DATABASE_URL_ENV} to a server where this role may create databases."
)


class PostgresUnavailable(RuntimeError):
    pass


def find_bindir() -> Path | None:
    candidates: list[Path] = []
    explicit = os.environ.get(TEST_BINDIR_ENV)
    if explicit:
        candidates.append(Path(explicit))
    candidates.append(HOMEBREW_BIN)
    on_path = shutil.which("initdb")
    if on_path:
        candidates.append(Path(on_path).parent)
    pg_config = shutil.which("pg_config")
    if pg_config:
        result = subprocess.run(
            [pg_config, "--bindir"], capture_output=True, text=True, check=False
        )
        if result.returncode == 0 and result.stdout.strip():
            candidates.append(Path(result.stdout.strip()))
    candidates.extend(
        Path(path)
        for path in sorted(
            glob.glob("/usr/lib/postgresql/*/bin"),
            key=lambda path: (
                int(Path(path).parent.name) if Path(path).parent.name.isdigit() else 0
            ),
            reverse=True,
        )
    )
    for candidate in candidates:
        if (candidate / "initdb").is_file() and (candidate / "pg_ctl").is_file():
            return candidate
    return None


def with_database(url: str, name: str) -> str:
    return urlsplit(url)._replace(path="/" + name).geturl()


@dataclass
class PostgresServer:
    """A server on which tests may create and drop databases."""

    admin_url: str
    stop_command: list[str] | None = None
    workdir: Path | None = None
    created: set[str] = field(default_factory=set)

    def url(self, name: str) -> str:
        return with_database(self.admin_url, name)

    def create_database(self, name: str, *, template: str | None = None) -> str:
        statement = sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
        if template is not None:
            statement = sql.SQL("{} TEMPLATE {}").format(
                statement, sql.Identifier(template)
            )
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(statement)
        self.created.add(name)
        return self.url(name)

    def drop_database(self, name: str) -> None:
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    sql.Identifier(name)
                )
            )
        self.created.discard(name)

    def close(self) -> None:
        if self.stop_command is None:
            for name in list(self.created):
                self.drop_database(name)
            return
        command, self.stop_command = self.stop_command, None
        subprocess.run(command, capture_output=True, check=False)
        if self.workdir is not None:
            shutil.rmtree(self.workdir, ignore_errors=True)


def start_server() -> PostgresServer:
    external = os.environ.get(TEST_DATABASE_URL_ENV)
    if external:
        try:
            with psycopg.connect(external, autocommit=True, connect_timeout=5):
                pass
        except psycopg.Error as error:
            raise PostgresUnavailable(
                f"{TEST_DATABASE_URL_ENV} is set but unreachable "
                f"({type(error).__name__})"
            ) from None
        return PostgresServer(admin_url=external)
    bindir = find_bindir()
    if bindir is None:
        raise PostgresUnavailable(MISSING)
    # Short path: Unix socket paths are limited to ~100 bytes on macOS.
    workdir = Path(tempfile.mkdtemp(prefix="wpg-"))
    data, socket_dir = workdir / "data", workdir / "s"
    socket_dir.mkdir()
    try:
        subprocess.run(
            [
                str(bindir / "initdb"),
                "-D",
                str(data),
                "-U",
                "postgres",
                "-A",
                "trust",
                "-E",
                "UTF8",
                "--locale=C",
                "--no-sync",
            ],
            capture_output=True,
            check=True,
        )
        options = (
            f"-k '{socket_dir}' -c listen_addresses='' -p 5432 -c fsync=off"
            " -c synchronous_commit=off -c full_page_writes=off"
        )
        subprocess.run(
            [
                str(bindir / "pg_ctl"),
                "-D",
                str(data),
                "-o",
                options,
                "-l",
                str(workdir / "postgres.log"),
                "-w",
                "start",
            ],
            capture_output=True,
            check=True,
        )
    except subprocess.CalledProcessError as error:
        log = workdir / "postgres.log"
        detail = log.read_text(errors="replace")[-2000:] if log.exists() else ""
        shutil.rmtree(workdir, ignore_errors=True)
        raise PostgresUnavailable(
            f"temporary PostgreSQL failed to start: {error.stderr!r} {detail}"
        ) from None
    server = PostgresServer(
        admin_url=f"postgresql://postgres@/postgres?host={quote(str(socket_dir), safe='')}",
        stop_command=[
            str(bindir / "pg_ctl"),
            "-D",
            str(data),
            "-m",
            "immediate",
            "-w",
            "stop",
        ],
        workdir=workdir,
    )
    # Backstop if the session ends without running fixture finalizers.
    atexit.register(server.close)
    return server


def unique_name(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class ManualClock:
    """Injected clock that moves only when a test says so."""

    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 11, 30, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> datetime:
        self.now += timedelta(**delta)
        return self.now
