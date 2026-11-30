"""Guards for a Wiki folder inside a git-tracked home vault.

A personal vault may auto-push to a remote, so Wiki writes (which can contain
call summaries) must not start unless git ignores the Wiki folder. The Wiki
store also records which vault and folder it serves; a changed location needs
an explicit ``weaver wiki-rebind`` instead of silently mixing two vaults.
"""

import os
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from weaver.config import ConfigError

if TYPE_CHECKING:
    from weaver.db.conn import Conn
    from weaver.db.database import Database

# Wiki state a rebind sets aside: the history repository and the tables that
# replaced wiki.sqlite3, wiki-compiler.sqlite3, wiki-documents.sqlite3,
# wiki-digest.sqlite3 and wiki-queries.sqlite3. Feedback and checkbox state
# belong to documents, not to a location, and stay.
STATE_FILES = ("wiki.git",)
PAGE_TABLES = (
    "wiki_page",
    "wiki_page_id",
    "wiki_pending_edit",
    "wiki_human_edit",
    "wiki_binding",
)
STATE_TABLES = (
    *PAGE_TABLES,
    "wiki_compiler_bookmark",
    "wiki_compiler_edit",
    "wiki_compiler_edit_failure",
    "wiki_compiler_edit_entry",
    "wiki_compiler_edit_proposal",
    "wiki_compiler_edit_hunk",
    "wiki_compiler_page",
    "wiki_generation",
    "wiki_compiler_section_failure",
    "wiki_compiler_unclassified",
    "wiki_compiler_batch",
    "wiki_compiler_batch_failure",
    "wiki_compiler_promotion",
    "wiki_compiler_project_correction",
    "wiki_compiler_project_activity",
    "wiki_document",
    "wiki_document_dirty",
    "wiki_document_failure",
    "wiki_document_kept_old",
    "wiki_digest_page",
    "wiki_digest_bookmark",
    "wiki_digest_summary",
    "wiki_digest_card",
    "wiki_query_bookmark",
)
# Store locks of those tables, in the order a transaction takes them.
STATE_LOCKS = ("wiki", "wiki-compiler", "wiki-digest", "wiki-documents", "wiki-queries")
BACKUP_TABLES = "postgres"
RESTORE_NOTE = """Wiki state set aside by Weaver (stop the server before restoring).
Each <table>.copy is PostgreSQL COPY text format with every column, identity
columns included. To restore, in psql for each table:
    DELETE FROM <table>;
    \\copy <table> FROM '<this directory>/<table>.copy'
then move each identity sequence past the restored rows, for example
    SELECT setval(pg_get_serial_sequence('wiki_pending_edit', 'row_id'),
                  COALESCE(max(row_id), 1), max(row_id) IS NOT NULL)
      FROM wiki_pending_edit;
(identity columns: wiki_pending_edit.row_id, wiki_human_edit.row_id,
wiki_compiler_unclassified.row_id, wiki_compiler_promotion.row_id,
wiki_compiler_project_correction.row_id). Move wiki.git back into the state
root as well when it was set aside.
"""
RECOVERY_NOTE = (
    "If the command stops after emptying the tables but before moving wiki.git, "
    "run it again with a new --backup directory: the first backup keeps the "
    "rows, the second moves wiki.git."
)


class VaultNotIgnored(ConfigError):
    """The vault is a git repository that does not ignore the Wiki folder."""


class WikiBindingChanged(ConfigError):
    """The Wiki state belongs to a different vault or folder."""


def check_vault_ignored(vault: Path, folder: str) -> None:
    """Raise ``VaultNotIgnored`` unless git ignores ``folder/`` in the vault.

    The vault may be nested inside a larger git repository, so git is always
    asked first; only a missing git binary falls back to reading .gitignore.
    """
    probe = f"{folder}/.weaver-probe.md"
    message = f"{vault}/.gitignore에 '{folder}/' 무시 규칙이 없어 Wiki 쓰기를 시작하지 않습니다"
    try:
        result = subprocess.run(
            ["git", "-C", str(vault), "check-ignore", "-q", "--no-index", "--", probe],
            capture_output=True,
        )
    except FileNotFoundError:
        _check_without_git(vault, folder, message)
        return
    if result.returncode == 0:
        return
    if result.returncode == 1:
        raise VaultNotIgnored(message)
    inside = subprocess.run(
        ["git", "-C", str(vault), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
    )
    if inside.returncode != 0 and "true" not in inside.stdout:
        # git reports it is not a repository (or the vault does not exist yet).
        return
    raise VaultNotIgnored(message)


def _check_without_git(vault: Path, folder: str, message: str) -> None:
    """Best effort when the git binary is missing."""
    resolved = vault.resolve()
    for directory in (resolved, *resolved.parents):
        if (directory / ".git").exists():
            if directory == resolved and _gitignore_lists(vault, folder):
                return
            raise VaultNotIgnored(message)


def _gitignore_lists(vault: Path, folder: str) -> bool:
    name = folder.strip("/")
    accepted = {name, f"{name}/", f"/{name}", f"/{name}/", f"{name}/**", f"/{name}/**"}
    try:
        lines = (vault / ".gitignore").read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    ignored = False
    for line in (raw.strip() for raw in lines):
        if line in accepted:
            ignored = True
        elif line.startswith("!") and line[1:] in accepted:
            ignored = False
    return ignored


def dump_tables(conn: "Conn", tables: Sequence[str], directory: Path) -> list[str]:
    """Write each table as COPY text into ``directory``; return non-empty ones.

    Files are fsynced before returning, so a caller that deletes the rows in
    the same transaction never commits before the copies are durable.
    """
    directory.mkdir(parents=True)
    (directory / "README.txt").write_text(RESTORE_NOTE)
    written: list[str] = []
    for table in tables:
        target = directory / f"{table}.copy"
        with (
            target.open("wb") as out,
            conn.cursor().copy(f"COPY {table} TO STDOUT") as copy,
        ):
            for data in copy:
                out.write(data)
            out.flush()
            os.fsync(out.fileno())
        if target.stat().st_size:
            written.append(table)
    _fsync_directory(directory)
    _fsync_directory(directory.parent)
    return written


def _fsync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def rebind(
    database: "Database", state_root: Path, backup: Path, vault: Path | None = None
) -> list[str]:
    """Set Wiki state aside in a new ``backup`` directory; return moved names.

    The Wiki tables are copied into ``backup/postgres`` and emptied in one
    transaction (the server must be stopped), then ``wiki.git`` is moved.
    Returned names are ``wiki.git`` and the tables that held rows. A failure
    before the tables are emptied removes ``backup`` so the same path can be
    retried; see ``RECOVERY_NOTE`` for a stop between the two steps.
    """
    from weaver.db.store import lock

    if vault is not None and backup.resolve().is_relative_to(vault.resolve()):
        raise ConfigError("backup directory must be outside the vault")
    if backup.exists():
        raise ConfigError("backup directory must not exist")
    if backup.resolve().is_relative_to(state_root.resolve()):
        raise ConfigError("backup directory must be outside the state root")
    backup.mkdir(parents=True)
    try:
        with database.uow() as uow:
            for name in STATE_LOCKS:
                lock(uow.conn, name)
            moved = dump_tables(uow.conn, STATE_TABLES, backup / BACKUP_TABLES)
            for table in STATE_TABLES:
                uow.conn.execute(f"DELETE FROM {table}")
    except BaseException:
        # Nothing was emptied: leave no half-written backup behind.
        shutil.rmtree(backup, ignore_errors=True)
        raise
    for name in STATE_FILES:
        source = state_root / name
        if source.exists():
            try:
                shutil.move(str(source), str(backup / name))
            except OSError as error:
                raise ConfigError(
                    f"{name} was not moved ({type(error).__name__}). {RECOVERY_NOTE}"
                ) from error
            moved.insert(0, name)
    return moved
