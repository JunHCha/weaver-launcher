"""SourceStore: originals outside the vault, a PostgreSQL index and receipts.

Bodies stay files under ``archive_root`` (never synced, never in the vault):

    payloads/<sha[:2]>/<sha256>.<ext>  content-addressed originals

The index (capture_id -> source_id, Source, manifests) is ``archive_source``
and ``archive_capture`` in PostgreSQL.

Commit order, each step durable before the next:

1. Stream the outbox body into a dot temporary next to its final name, checking
   size and sha256 again (the synced file may have changed since Courier
   verified it), fsync, then hard-link to the final name, which never replaces
   an existing file, and fsync the directory.
2. One transaction under the archive store lock inserts the Source (first
   manifest only) and the capture row (manifest verbatim and the exact receipt
   bytes). The body is never written inside that transaction.
``commit`` stops here: HTTP returns the Receipt stored in the index.
The legacy file adapter (``put``/``accept``/``confirm``) then optionally:

3. Publishes ``receipts/<capture_id>.json`` via ``ReceiptPublisher``.

A crash after 1 leaves an unindexed body that the retry reuses after hashing
it; a crash after 2 leaves an indexed capture whose receipt ``confirm``
re-publishes byte-identically. An indexed Source whose body file is missing is
refused (``ArchiveIntegrityError``), never re-linked to other bytes. A receipt therefore only ever means "the body,
metadata and index are durable here", never that Spinner or Loom are done.
"""

import contextlib
import errno
import hashlib
import os
import re
import secrets
import stat
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from weaver.config import ServerConfig
from weaver.courier.atomic import fsync_directory, full_fsync, write_bytes_atomic
from weaver.courier.ports import (
    CaptureConflict,
    CaptureStatus,
    CaptureStore,
    VerifiedCapture,
)
from weaver.db.database import Database, UnitOfWork
from weaver.db.store import Store, storable
from weaver.schema import Manifest, Receipt, Source
from weaver.schema.internal import ArchivedSource

from .ulid import new_source_id

PAYLOADS = "payloads"
# Own copy temporaries older than this are crash leftovers.
STALE_TEMPORARY_SECONDS = 600.0
_CHUNK = 1 << 20
_TEMPORARY = re.compile(r"^\.[0-9a-f]{64}\.[0-9a-f]{16}\.tmp$")
_OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class SourceStore(Protocol):
    def put(self, manifest: Manifest, payload: Path) -> Source:
        """Persist once, returning the existing Source for a duplicate."""
        ...

    def get(self, source_id: str) -> Source: ...


class ArchiveError(Exception):
    """Archive failure. Messages never quote payload or manifest content."""


class SourceNotFound(ArchiveError, LookupError):
    pass


class PayloadMismatch(ArchiveError):
    """The body to archive no longer matches the manifest size or sha256."""


class ArchiveIntegrityError(ArchiveError):
    """A file already at an archive path does not hold the expected bytes."""


@dataclass(frozen=True)
class CaptureRecord:
    """One manifest exactly as received, and the receipt published for it."""

    manifest: Manifest
    receipt: Receipt
    capture_host: str | None = None


def _write_chunk(fd: int, chunk: bytes) -> None:
    view = memoryview(chunk)
    while view:
        view = view[os.write(fd, view) :]


def _fsync_directory(directory: Path) -> None:
    # Strict: a receipt may let the phone delete audio, so failures propagate.
    fsync_directory(directory, strict=True)


def _payload_ref(manifest: Manifest) -> str:
    _, dot, extension = manifest.payload.rpartition("/")[2].partition(".")
    suffix = f".{extension}" if dot else ""
    return f"{PAYLOADS}/{manifest.sha256[:2]}/{manifest.sha256}{suffix}"


def _hash_file(path: Path) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    with path.open("rb") as stream:
        while chunk := stream.read(_CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


class ReceiptPublisher:
    """File transport adapter for already committed, byte-identical Receipts."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def publish(self, capture_id: str, data: bytes) -> None:
        final = self.directory / f"{capture_id}.json"
        with contextlib.suppress(OSError):
            if not final.is_symlink() and final.read_bytes() == data:
                return
        write_bytes_atomic(final, data)


class ArchiveIndex(Store):
    """Read side of the archive index (``archive_source``, ``archive_capture``).

    Needs no ``archive_root``: policy checks and the dictionary use it without
    touching payload files.
    """

    lock_name = "archive"

    def get(self, source_id: str) -> Source:
        with self._read() as conn:
            row = conn.execute(
                "SELECT source_json FROM archive_source WHERE source_id = %s",
                (source_id,),
            ).fetchone()
        if row is None:
            raise SourceNotFound("unknown source_id")
        return Source.model_validate_json(row["source_json"])

    # ---- Spinner-facing queries ---------------------------------------------

    def captures_for(self, source_id: str) -> list[CaptureRecord]:
        """Every manifest linked to this Source, in arrival order."""
        with self._snapshot() as conn:
            if (
                conn.execute(
                    "SELECT 1 FROM archive_source WHERE source_id = %s", (source_id,)
                ).fetchone()
                is None
            ):
                raise SourceNotFound("unknown source_id")
            rows = conn.execute(
                "SELECT manifest_json, receipt_json, capture_host"
                " FROM archive_capture WHERE source_id = %s ORDER BY seq",
                (source_id,),
            ).fetchall()
        return [
            CaptureRecord(
                Manifest.model_validate_json(row["manifest_json"]),
                Receipt.model_validate_json(row["receipt_json"]),
                row["capture_host"],
            )
            for row in rows
        ]

    def capture_manifests(self, source_id: str) -> list[Manifest]:
        """Manifests linked to ``source_id`` (none for an unknown Source)."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT manifest_json FROM archive_capture WHERE source_id = %s"
                " ORDER BY seq",
                (source_id,),
            ).fetchall()
        return [Manifest.model_validate_json(row["manifest_json"]) for row in rows]

    def stored_capture(self, capture_id: str) -> tuple[Manifest, Receipt] | None:
        """The original manifest and receipt of a durably stored capture."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT manifest_json, receipt_json FROM archive_capture"
                " WHERE capture_id = %s",
                (capture_id,),
            ).fetchone()
        if row is None:
            return None
        return (
            Manifest.model_validate_json(row["manifest_json"]),
            Receipt.model_validate_json(row["receipt_json"]),
        )

    def has_body(self, sha256: str) -> bool:
        with self._read() as conn:
            row = conn.execute(
                "SELECT 1 FROM archive_source WHERE sha256 = %s", (sha256,)
            ).fetchone()
        return row is not None

    def has_webex_source(self) -> bool:
        """Whether any archived Source is (or, unreadable, may be) from Webex."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT 1 FROM archive_source"
                " WHERE channel = 'webex' OR channel IS NULL LIMIT 1"
            ).fetchone()
        return row is not None

    def source_for_capture(self, capture_id: str) -> str | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT source_id FROM archive_capture WHERE capture_id = %s",
                (capture_id,),
            ).fetchone()
        return None if row is None else str(row["source_id"])

    def source_ids(self) -> list[str]:
        """Every archived source_id in arrival order."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT source_id FROM archive_source ORDER BY row_id"
            ).fetchall()
        return [str(row["source_id"]) for row in rows]

    def sources(self) -> list[Source]:
        """Received Sources in arrival order. "Received" is not "processed":
        Spinner and Loom keep their own completion state."""
        return [Source.model_validate_json(raw) for _, raw in self.source_rows()]

    def source_rows(self, exclude: Collection[str] = ()) -> list[tuple[str, str]]:
        """(source_id, source_json) in arrival order, without validation, minus
        ``exclude`` (filtered in SQL). Callers validate each row on its own so
        one damaged row cannot stop the rest; payload bodies are not read."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT source_id, source_json FROM archive_source"
                " WHERE NOT (source_id = ANY(%s)) ORDER BY row_id",
                (list(exclude),),
            ).fetchall()
        return [(str(row["source_id"]), str(row["source_json"])) for row in rows]

    # ---- Courier CaptureStore ------------------------------------------------

    def status(self, capture_id: str, sha256: str) -> CaptureStatus:
        with self._read() as conn:
            row = conn.execute(
                "SELECT sha256 FROM archive_capture WHERE capture_id = %s",
                (capture_id,),
            ).fetchone()
        if row is None:
            return "new"
        return "stored" if row["sha256"] == sha256 else "conflict"


class ArchiveStore(ArchiveIndex):
    """SourceStore and Courier CaptureStore over one ``archive_root``.

    Safe for several threads and processes: index writes hold the archive
    store lock (``weaver.db.store``) and bodies are linked, never replaced.
    """

    def __init__(
        self,
        source: Database | UnitOfWork,
        archive_root: Path,
        receipts: Path | None = None,
        *,
        new_id: Callable[[], str] = new_source_id,
    ) -> None:
        super().__init__(source)
        self.root = archive_root
        self.receipts = receipts
        self.receipt_publisher = ReceiptPublisher(receipts) if receipts else None
        self._new_id = new_id
        os.chmod(archive_root, 0o700)
        payloads = archive_root / PAYLOADS
        payloads.mkdir(mode=0o700, exist_ok=True)
        self.sweep_temporaries()

    @classmethod
    def from_config(
        cls,
        source: Database | UnitOfWork,
        config: ServerConfig,
        *,
        new_id: Callable[[], str] = new_source_id,
    ) -> "ArchiveStore":
        return cls(source, config.archive_root, config.courier.receipts, new_id=new_id)

    # ---- SourceStore ---------------------------------------------------------

    def put(self, manifest: Manifest, payload: Path) -> Source:
        """Archive once per body hash, index the capture, then publish its receipt.

        Same capture_id and sha256 returns the existing Source. A new capture_id
        with a stored body links to the existing Source. The same capture_id
        with another sha256 raises ``CaptureConflict`` and changes nothing.
        """
        source = self.commit(manifest, payload)
        self.confirm(manifest.capture_id)
        return source

    def commit(self, manifest: Manifest, payload: Path) -> Source:
        """Durably archive a capture without publishing a shared-folder Receipt.

        HTTP uses this boundary; ``put``/``accept``/``confirm`` are the legacy
        file adapter and may fail publication after this commit succeeds.
        """
        source, _ = self._persist(manifest, payload)
        return source

    def locate(self, source_id: str) -> ArchivedSource:
        """The Source and its local archived body, for Spinner to read."""
        source = self.get(source_id)
        return ArchivedSource(
            source=source, payload_path=self.root / source.payload_ref
        )

    # ---- Courier CaptureStore ------------------------------------------------

    def confirm(self, capture_id: str) -> None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT receipt_json FROM archive_capture WHERE capture_id = %s",
                (capture_id,),
            ).fetchone()
        if row is None:
            raise SourceNotFound("unknown capture_id")
        self._publish_receipt(capture_id, row["receipt_json"].encode("utf-8"))

    def republish_receipts(self) -> None:
        """Explicit HTTP-to-files rollback, including captures whose response was lost."""
        if self.receipt_publisher is None:
            raise ValueError("file Receipt publisher is not configured")
        directory = self.receipt_publisher.directory
        if directory.is_symlink():
            raise OSError("Receipt directory is a symlink")
        directory.mkdir(parents=True, exist_ok=True)
        with self._read() as conn:
            captures = conn.execute(
                "SELECT capture_id FROM archive_capture ORDER BY seq"
            ).fetchall()
        for row in captures:
            self.confirm(row["capture_id"])

    def accept(self, capture: VerifiedCapture) -> None:
        self.put(capture.manifest, capture.payload_path)

    # ---- maintenance ---------------------------------------------------------

    def sweep_temporaries(self) -> list[Path]:
        """Remove our own copy temporaries old enough that no write is in flight."""
        threshold = time.time() - STALE_TEMPORARY_SECONDS
        removed = []
        for directory in (self.root / PAYLOADS).iterdir():
            if not directory.is_dir() or directory.is_symlink():
                continue
            for path in directory.iterdir():
                if not _TEMPORARY.fullmatch(path.name):
                    continue
                with contextlib.suppress(OSError):
                    info = path.lstat()
                    if stat.S_ISREG(info.st_mode) and info.st_mtime < threshold:
                        path.unlink()
                        removed.append(path)
        return removed

    # ---- internals -----------------------------------------------------------

    def _persist(self, manifest: Manifest, payload: Path) -> tuple[Source, bytes]:
        known = self._known_capture(manifest)
        if known is not None:
            return known
        with self._read() as conn:
            row = conn.execute(
                "SELECT payload_ref FROM archive_source WHERE sha256 = %s",
                (manifest.sha256,),
            ).fetchone()
        if row is None:
            payload_ref = _payload_ref(manifest)
            # The body is durable before any index row names it.
            self._store_payload(manifest, payload, payload_ref)
        else:
            payload_ref = str(row["payload_ref"])
            if not (self.root / payload_ref).is_file():
                raise ArchiveIntegrityError("indexed payload is missing")
        return self._index_capture(manifest, payload_ref)

    def _known_capture(self, manifest: Manifest) -> tuple[Source, bytes] | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT c.sha256, s.source_json, c.receipt_json FROM archive_capture c"
                " JOIN archive_source s USING (source_id) WHERE c.capture_id = %s",
                (manifest.capture_id,),
            ).fetchone()
        if row is None:
            return None
        if row["sha256"] != manifest.sha256:
            raise CaptureConflict()
        return (
            Source.model_validate_json(row["source_json"]),
            row["receipt_json"].encode("utf-8"),
        )

    def _store_payload(self, manifest: Manifest, payload: Path, ref: str) -> None:
        final = self.root / ref
        directory = final.parent
        directory.mkdir(mode=0o700, exist_ok=True)
        # Always: the shard may have been created by a run that crashed before
        # making its entry durable.
        _fsync_directory(directory.parent)
        if final.exists():
            self._check_existing(final, manifest)
            # A crash after link() may have preceded the directory fsync.
            _fsync_directory(directory)
            return
        temporary = directory / f".{manifest.sha256}.{secrets.token_hex(8)}.tmp"
        try:
            source_fd = os.open(payload, _OPEN_FLAGS)
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise PayloadMismatch("payload is a symlink") from None
            raise
        try:
            if not stat.S_ISREG(os.fstat(source_fd).st_mode):
                raise PayloadMismatch("payload is not a regular file")
            target_fd = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600
            )
            try:
                digest, size = hashlib.sha256(), 0
                while chunk := os.read(source_fd, _CHUNK):
                    size += len(chunk)
                    if size > manifest.size:
                        raise PayloadMismatch("payload larger than manifest")
                    digest.update(chunk)
                    _write_chunk(target_fd, chunk)
                if size != manifest.size or digest.hexdigest() != manifest.sha256:
                    raise PayloadMismatch("payload differs from manifest")
                full_fsync(target_fd)
            finally:
                os.close(target_fd)
            try:
                os.link(temporary, final)  # never replaces an existing file
            except FileExistsError:
                self._check_existing(final, manifest)  # a concurrent identical put
        except BaseException:
            with contextlib.suppress(OSError):
                temporary.unlink()
            raise
        finally:
            os.close(source_fd)
        temporary.unlink()
        _fsync_directory(directory)

    def _check_existing(self, final: Path, manifest: Manifest) -> None:
        if final.is_symlink() or not final.is_file():
            raise ArchiveIntegrityError("archive path is not a regular file")
        if _hash_file(final) != (manifest.sha256, manifest.size):
            raise ArchiveIntegrityError("archive path holds other bytes")

    def _index_capture(
        self, manifest: Manifest, payload_ref: str
    ) -> tuple[Source, bytes]:
        with self._write() as conn:
            row = conn.execute(
                "SELECT sha256, source_id, receipt_json FROM archive_capture"
                " WHERE capture_id = %s",
                (manifest.capture_id,),
            ).fetchone()
            if row is not None:  # a concurrent put of the same capture won
                if row["sha256"] != manifest.sha256:
                    raise CaptureConflict()
                stored = conn.execute(
                    "SELECT source_json FROM archive_source WHERE source_id = %s",
                    (row["source_id"],),
                ).fetchone()
                assert stored is not None  # archive_capture references it
                return (
                    Source.model_validate_json(stored["source_json"]),
                    row["receipt_json"].encode("utf-8"),
                )
            existing = conn.execute(
                "SELECT source_json FROM archive_source WHERE sha256 = %s",
                (manifest.sha256,),
            ).fetchone()
            if existing is None:
                source = Source(
                    schema_version=1,
                    source_id=self._new_id(),
                    capture_id=manifest.capture_id,
                    kind=manifest.kind,
                    channel=manifest.channel,
                    captured_at=manifest.captured_at,
                    occurred_at=manifest.occurred_at,
                    sha256=manifest.sha256,
                    hints=manifest.hints,
                    payload_ref=payload_ref,
                )
                conn.execute(
                    "INSERT INTO archive_source"
                    " (source_id, sha256, payload_ref, channel, source_json)"
                    " VALUES (%s, %s, %s, %s, %s)",
                    (
                        source.source_id,
                        source.sha256,
                        source.payload_ref,
                        source.channel,
                        source.model_dump_json(),
                    ),
                )
            else:
                source = Source.model_validate_json(existing["source_json"])
            receipt = Receipt(
                schema_version=1,
                capture_id=manifest.capture_id,
                source_id=source.source_id,
                sha256=manifest.sha256,
                received_at=self.clock(),
            ).model_dump_json()
            conn.execute(
                "INSERT INTO archive_capture (capture_id, source_id, sha256,"
                " manifest_json, receipt_json, capture_host)"
                " VALUES (%s, %s, %s, %s, %s, %s)",
                (
                    manifest.capture_id,
                    source.source_id,
                    manifest.sha256,
                    manifest.model_dump_json(),
                    receipt,
                    storable(manifest.capture_host),
                ),
            )
        return source, receipt.encode("utf-8")

    def _publish_receipt(self, capture_id: str, data: bytes) -> None:
        if self.receipt_publisher is None:
            raise ValueError("file Receipt publisher is not configured")
        self.receipt_publisher.publish(capture_id, data)


if TYPE_CHECKING:

    def _conforms(store: ArchiveStore) -> tuple[SourceStore, CaptureStore]:
        return store, store
