"""capture upload: payload, then manifest, then a durable Receipt.

A payload PUT only stages bytes in private storage; it is not a Receipt. Its
staging row is one Unit of Work after the file is durable. The manifest PUT
makes the staged body durable in the archive first (outside any transaction),
then indexes the capture and drops its staging row in one Unit of Work (store
locks ``archive``, ``mobile``, ``pipeline``); the archive's capture/sha rules
(and its Receipt) are the journal. The same unit records the ``collect``
stage, registers ``source.interpret`` for a new Source and creates its
progress item (``weaver.work.collect``), so the worker starts on it at once.
The staged file is removed after that commit.
"""

import hashlib
import logging
import os
import re
from collections.abc import AsyncIterator
from datetime import UTC, timedelta
from pathlib import Path

import anyio.to_thread
from pydantic import ValidationError

from weaver.api.limits import run_write
from weaver.archive import ArchiveIndex, ArchiveStore, CaptureConflict, PayloadMismatch
from weaver.db.database import Database
from weaver.fsio import fsync_directory
from weaver.schema import Manifest, Receipt
from weaver.schema.models import ULID
from weaver.work.collect import COLLECT_LOCKS, record_collected

from .errors import ApiError
from .store import MobileStore

logger = logging.getLogger("weaver.mobile")
CAPTURE_ID = re.compile(rf"^cap_{ULID}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
MAX_MANIFEST_BYTES = 64 * 1024
_CHUNK = 1 << 20


INDEX_LOCKS = ("archive", "mobile", *COLLECT_LOCKS)


def _create(path: Path) -> int:
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)


def _write(descriptor: int, data: bytes, digest: "hashlib._Hash") -> None:
    digest.update(data)
    view = memoryview(data)
    while view:
        view = view[os.write(descriptor, view) :]


def _publish(descriptor: int, temporary: Path, final: Path, directory: Path) -> None:
    """fsync and close the staged body, then move it to its final name."""
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, final)
    fsync_directory(directory)


class CaptureService:
    def __init__(
        self,
        database: Database,
        archive: ArchiveStore,
        staging: Path,
        *,
        max_payload_bytes: int,
        staging_days: int,
        failure_limit: int = 5,
    ) -> None:
        self.database = database
        self.failure_limit = failure_limit
        self.archive = archive
        self.store = MobileStore(database)
        self.staging = staging
        self.max_payload_bytes = max_payload_bytes
        self.staging_days = staging_days
        staging.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(staging, 0o700)

    def _path(self, capture_id: str) -> Path:
        return self.staging / f"{capture_id}.bin"

    @staticmethod
    def check_id(capture_id: str) -> None:
        if not CAPTURE_ID.fullmatch(capture_id):
            raise ApiError(422, "invalid_capture_id")

    async def put_payload(
        self,
        capture_id: str,
        device_id: str,
        declared: int | None,
        sha256: str | None,
        body: AsyncIterator[bytes],
    ) -> tuple[int, dict[str, object]]:
        self.check_id(capture_id)
        if declared is None:
            raise ApiError(411, "length_required")
        if sha256 is None or not SHA256.fullmatch(sha256):
            raise ApiError(422, "invalid_sha256")
        if declared > self.max_payload_bytes:
            raise ApiError(413, "too_large")
        known = await anyio.to_thread.run_sync(self._known_payload, capture_id, sha256)
        if known is not None:
            return 200, {"capture_id": capture_id, "state": known}
        # Every file system call runs on a worker thread: this event loop also
        # serves the web UI and the other listeners. The body is streamed in
        # bounded buffers, never held whole in memory.
        temporary = self.staging / f".{capture_id}.{os.urandom(8).hex()}.part"
        digest = hashlib.sha256()
        size = 0
        descriptor: int | None = None
        try:
            descriptor = await anyio.to_thread.run_sync(_create, temporary)
            pending = bytearray()
            async for chunk in body:
                size += len(chunk)
                # Bound by what is actually read, not by the header alone.
                if size > declared or size > self.max_payload_bytes:
                    raise ApiError(400, "length_mismatch")
                pending.extend(chunk)
                if len(pending) >= _CHUNK:
                    await anyio.to_thread.run_sync(
                        _write, descriptor, bytes(pending), digest
                    )
                    pending.clear()
            if pending:
                await anyio.to_thread.run_sync(
                    _write, descriptor, bytes(pending), digest
                )
            if size != declared:
                raise ApiError(400, "length_mismatch", retryable=True)
            if digest.hexdigest() != sha256:
                raise ApiError(422, "sha256_mismatch")
            done, descriptor = descriptor, None
            await anyio.to_thread.run_sync(
                _publish, done, temporary, self._path(capture_id), self.staging
            )
        except BaseException:
            # Also on cancellation (a dropped client), so no await here.
            if descriptor is not None:
                os.close(descriptor)
            temporary.unlink(missing_ok=True)
            raise
        await run_write(self._stage, capture_id, device_id, sha256, size)
        return 201, {"capture_id": capture_id, "state": "staged"}

    def _known_payload(self, capture_id: str, sha256: str) -> str | None:
        """``stored`` or ``staged`` when this body already arrived, else None."""
        stored = self.archive.stored_capture(capture_id)
        if stored is not None:
            if stored[1].sha256 != sha256:
                raise ApiError(409, "capture_conflict")
            return "stored"
        staged = self.store.staged(capture_id)
        if staged is not None and self._path(capture_id).is_file():
            if staged[1] != sha256:
                raise ApiError(409, "payload_conflict")
            return "staged"
        return None

    def _stage(self, capture_id: str, device_id: str, sha256: str, size: int) -> None:
        with self.database.uow() as uow:
            uow.lock_stores("mobile")
            MobileStore(uow).stage(capture_id, device_id, sha256, size)

    def put_manifest(self, capture_id: str, raw: bytes) -> tuple[int, Receipt]:
        self.check_id(capture_id)
        if len(raw) > MAX_MANIFEST_BYTES:
            raise ApiError(413, "too_large")
        try:
            manifest = Manifest.model_validate_json(raw)
        except ValidationError:
            raise ApiError(422, "invalid_manifest") from None
        if manifest.capture_id != capture_id:
            raise ApiError(422, "id_mismatch")
        stem, dot, extension = manifest.payload.partition(".")
        if (
            "/" in manifest.payload
            or stem != capture_id
            or not dot
            or extension == "json"
        ):
            raise ApiError(422, "invalid_payload")
        known = self.archive.stored_capture(capture_id)
        if known is not None:
            original, receipt = known
            if original.sha256 != manifest.sha256:
                raise ApiError(409, "capture_conflict")
            if original != manifest:
                raise ApiError(409, "manifest_conflict")
            self._release(capture_id)
            return 200, receipt
        # Checked after the idempotent replay: a call stored before this policy keeps its 200.
        if manifest.channel == "call" and manifest.occurred_at is None:
            raise ApiError(422, "call_occurred_at_required")
        path = self._path(capture_id)
        staged = self.store.staged(capture_id)
        if staged is None or not path.is_file():
            if not self.archive.has_body(manifest.sha256):
                raise ApiError(409, "payload_missing", retryable=True)
        elif (staged[1], staged[2]) != (manifest.sha256, manifest.size):
            raise ApiError(409, "payload_mismatch")
        try:
            # The body is durable before the unit that names it commits.
            payload_ref = self.archive.store_body(manifest, path)
            with self.database.uow() as uow:
                uow.lock_stores(*INDEX_LOCKS)
                index = ArchiveIndex(uow)
                source, _ = index.index_capture(
                    manifest, payload_ref, new_id=self.archive.new_id
                )
                MobileStore(uow).unstage(capture_id)
                stored = index.stored_capture(capture_id)
                record_collected(uow, source, failure_limit=self.failure_limit)
        except CaptureConflict:
            raise ApiError(409, "capture_conflict") from None
        except PayloadMismatch:
            raise ApiError(422, "payload_mismatch") from None
        except OSError:
            logger.error("capture commit failed: io_error")
            raise ApiError(503, "storage_unavailable", retryable=True) from None
        assert stored is not None
        path.unlink(missing_ok=True)
        return 201, stored[1]

    def receipt(self, capture_id: str) -> Receipt:
        self.check_id(capture_id)
        stored = self.archive.stored_capture(capture_id)
        if stored is None:
            raise ApiError(404, "receipt_not_found")
        return stored[1]

    def _release(self, capture_id: str) -> None:
        """The archive owns the body now; staged copies are no longer needed."""
        with self.database.uow() as uow:
            uow.lock_stores("mobile")
            MobileStore(uow).unstage(capture_id)
        self._path(capture_id).unlink(missing_ok=True)

    def collect_garbage(self) -> list[str]:
        """Drop uncommitted staging older than ``staging_days``; archives stay.

        Age is measured on the store's clock, the same clock that stamped the
        staging rows. A staged body file without a row (the process died
        between the index commit and removing the file) is dropped once its
        modification time is older than the same cutoff. Uploads in progress
        write dot-prefixed ``.part`` files, which are never touched here.
        """
        moment = self.store.clock() - timedelta(days=self.staging_days)
        cutoff = moment.astimezone(UTC).isoformat(timespec="microseconds")
        removed = []
        for capture_id in self.store.expired_staged(cutoff):
            if self.archive.stored_capture(capture_id) is None:
                self._release(capture_id)
                removed.append(capture_id)
        for path in sorted(self.staging.glob("cap_*.bin")):
            capture_id = path.name.removesuffix(".bin")
            if not CAPTURE_ID.fullmatch(capture_id) or capture_id in removed:
                continue
            try:
                old = path.stat().st_mtime < moment.timestamp()
            except FileNotFoundError:
                continue
            if old and self.store.staged(capture_id) is None:
                path.unlink(missing_ok=True)
                removed.append(capture_id)
        return removed
