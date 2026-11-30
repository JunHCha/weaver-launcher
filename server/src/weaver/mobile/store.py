"""Durable phone-API state: devices, the operation journal and the change feed.

PostgreSQL tables ``mobile_*`` (migration 0002). Tokens are stored only as
SHA-256 hashes. Journal rows keep opaque IDs, hashes and codes; the validated
request body is kept only until the operation is applied, so that the resident
runtime can finish it after a restart. Timestamps are returned as UTC ISO
strings with microseconds, as the phone contract shows them.
"""

import hashlib
import json
import secrets
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal

from weaver.db.conn import Conn
from weaver.db.database import Database, UnitOfWork
from weaver.db.store import Store

SCOPES = ("read", "capture", "review", "action", "edit")
OperationKind = Literal[
    "verdict",
    "action_result",
    "tag_edit",
    "dictionary_edit",
    "request_edit",
    "feedback_edit",
]
OperationStatus = Literal["queued", "applying", "applied", "failed", "stale"]
TOKEN_PREFIX = "wvr_"
SCHEMA_VERSION = 1


class DeviceError(Exception):
    """A device or pairing request that cannot be honoured; the message is a code."""


@dataclass(frozen=True)
class Device:
    device_id: str
    label: str
    node_id: str
    login_name: str | None
    scopes: frozenset[str]
    executor: bool
    created_at: str
    revoked_at: str | None

    @property
    def active(self) -> bool:
        return self.revoked_at is None


@dataclass(frozen=True)
class Operation:
    operation_id: str
    kind: OperationKind
    device_id: str
    key: str
    content_hash: str
    status: OperationStatus
    error: str | None
    target_id: str
    target_revision: int | None
    payload: str | None
    result: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class FeedItem:
    seq: int
    kind: str
    resource_id: str
    revision: int | None
    op: Literal["upsert", "tombstone"]
    digest: str
    body: str | None


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def content_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


_DEVICE_COLUMNS = (
    "device_id, label, node_id, login_name, token_hash, scopes, executor,"
    " created_at, revoked_at"
)
_OP_COLUMNS = (
    "operation_id, kind, device_id, key, content_hash, status, error, target_id,"
    " target_revision, payload, result, created_at, updated_at"
)
_FEED_COLUMNS = "seq, kind, resource_id, revision, op, digest, body"


def _device(row: Mapping[str, Any]) -> Device:
    return Device(
        device_id=str(row["device_id"]),
        label=str(row["label"]),
        node_id=str(row["node_id"]),
        login_name=None if row["login_name"] is None else str(row["login_name"]),
        scopes=frozenset(str(row["scopes"]).split(",")),
        executor=bool(row["executor"]),
        created_at=iso(row["created_at"]),
        revoked_at=None if row["revoked_at"] is None else iso(row["revoked_at"]),
    )


def _operation(row: Mapping[str, Any]) -> Operation:
    return Operation(
        operation_id=str(row["operation_id"]),
        kind=row["kind"],
        device_id=str(row["device_id"]),
        key=str(row["key"]),
        content_hash=str(row["content_hash"]),
        status=row["status"],
        error=None if row["error"] is None else str(row["error"]),
        target_id=str(row["target_id"]),
        target_revision=(
            None if row["target_revision"] is None else int(row["target_revision"])
        ),
        payload=None if row["payload"] is None else str(row["payload"]),
        result=None if row["result"] is None else str(row["result"]),
        created_at=iso(row["created_at"]),
        updated_at=iso(row["updated_at"]),
    )


def _feed_item(row: Mapping[str, Any]) -> FeedItem:
    return FeedItem(
        int(row["seq"]),
        str(row["kind"]),
        str(row["resource_id"]),
        None if row["revision"] is None else int(row["revision"]),
        row["op"],
        str(row["digest"]),
        None if row["body"] is None else str(row["body"]),
    )


class MobileStore(Store):
    lock_name = "mobile"

    def __init__(self, source: Database | UnitOfWork) -> None:
        super().__init__(source)
        # The one constructor that writes (see AGENTS.md): server identity is
        # created on first start. Insert-if-missing needs no store lock.
        with self._tx() as conn, conn.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO mobile_meta (key, value) VALUES (%s, %s)"
                " ON CONFLICT (key) DO NOTHING",
                [
                    ("server_id", "srv_" + uuid.uuid4().hex),
                    ("feed_epoch", "ep_" + uuid.uuid4().hex),
                    ("schema_version", str(SCHEMA_VERSION)),
                ],
            )

    def _meta(self, conn: Conn, key: str) -> str | None:
        row = conn.execute(
            "SELECT value FROM mobile_meta WHERE key=%s", (key,)
        ).fetchone()
        return None if row is None else str(row["value"])

    def _required_meta(self, key: str) -> str:
        with self._read() as conn:
            value = self._meta(conn, key)
        assert value is not None, "created by MobileStore()"
        return value

    @property
    def server_id(self) -> str:
        return self._required_meta("server_id")

    @property
    def feed_epoch(self) -> str:
        return self._required_meta("feed_epoch")

    # ---- devices -------------------------------------------------------------

    def create_device(
        self,
        label: str,
        node_id: str,
        scopes: frozenset[str],
        *,
        login_name: str | None = None,
        executor: bool = False,
    ) -> tuple[Device, str]:
        """Return the device and its token; the token is shown exactly once."""
        if not label.strip() or not node_id.strip():
            raise DeviceError("invalid_device")
        if not scopes or scopes - set(SCOPES):
            raise DeviceError("invalid_scope")
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)  # 256 bits
        device_id = "dev_" + uuid.uuid4().hex
        with self._write() as conn:
            if executor:
                if conn.execute(
                    "SELECT 1 FROM mobile_device WHERE executor AND revoked_at IS NULL"
                ).fetchone():
                    raise DeviceError("executor_exists")
                if "action" not in scopes:
                    raise DeviceError("executor_needs_action_scope")
            conn.execute(
                f"INSERT INTO mobile_device ({_DEVICE_COLUMNS})"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,NULL)",
                (
                    device_id,
                    label,
                    node_id,
                    login_name,
                    hash_token(token),
                    ",".join(sorted(scopes)),
                    executor,
                    self.clock(),
                ),
            )
        device = self.device(device_id)
        assert device is not None
        return device, token

    def device(self, device_id: str) -> Device | None:
        with self._read() as conn:
            row = conn.execute(
                f"SELECT {_DEVICE_COLUMNS} FROM mobile_device WHERE device_id=%s",
                (device_id,),
            ).fetchone()
        return None if row is None else _device(row)

    def device_for_token(self, token: str) -> Device | None:
        """Look up by hash; revoked devices are returned so callers can say why."""
        digest = hash_token(token)
        with self._read() as conn:
            row = conn.execute(
                f"SELECT {_DEVICE_COLUMNS} FROM mobile_device WHERE token_hash=%s",
                (digest,),
            ).fetchone()
        if row is None or not secrets.compare_digest(str(row["token_hash"]), digest):
            return None
        return _device(row)

    def devices(self) -> list[Device]:
        with self._read() as conn:
            rows = conn.execute(
                f"SELECT {_DEVICE_COLUMNS} FROM mobile_device"
                " ORDER BY created_at, row_id"
            ).fetchall()
        return [_device(row) for row in rows]

    def revoke(self, device_id: str) -> bool:
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE mobile_device SET revoked_at=%s, executor=false"
                " WHERE device_id=%s AND revoked_at IS NULL",
                (self.clock(), device_id),
            )
            return cursor.rowcount == 1

    def executor(self) -> Device | None:
        with self._read() as conn:
            row = conn.execute(
                f"SELECT {_DEVICE_COLUMNS} FROM mobile_device"
                " WHERE executor AND revoked_at IS NULL"
            ).fetchone()
        return None if row is None else _device(row)

    # ---- Shepherd instances (capture-only devices) ----------------------------

    def register_shepherd(
        self,
        instance_id: str,
        token_hash: str,
        *,
        node_id: str,
        login_name: str | None,
        transport: str,
        publish: Callable[[], None],
    ) -> str:
        """Create or rotate the capture-only device of a Shepherd instance.

        ``publish`` writes the credential inside the transaction, before COMMIT,
        so an interrupted registration fails closed.
        """
        with self._write() as conn:
            row = conn.execute(
                "SELECT device_id FROM mobile_shepherd WHERE instance_id=%s",
                (instance_id,),
            ).fetchone()
            device_id = str(row["device_id"]) if row else "dev_" + uuid.uuid4().hex
            publish()
            conn.execute(
                f"INSERT INTO mobile_device ({_DEVICE_COLUMNS})"
                " VALUES (%s,%s,%s,%s,%s,'capture',false,%s,NULL)"
                " ON CONFLICT (device_id) DO UPDATE SET node_id=excluded.node_id,"
                " login_name=excluded.login_name, token_hash=excluded.token_hash,"
                " scopes='capture', executor=false, revoked_at=NULL",
                (
                    device_id,
                    instance_id,
                    node_id,
                    login_name,
                    token_hash,
                    self.clock(),
                ),
            )
            conn.execute(
                "INSERT INTO mobile_shepherd (instance_id, device_id, transport)"
                " VALUES (%s,%s,%s) ON CONFLICT (instance_id) DO UPDATE"
                " SET device_id=excluded.device_id, transport=excluded.transport",
                (instance_id, device_id, transport),
            )
        return device_id

    def shepherd_transport(self, device_id: str) -> str | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT transport FROM mobile_shepherd WHERE device_id=%s",
                (device_id,),
            ).fetchone()
        return None if row is None else str(row["transport"])

    def shepherd_device(self, instance_id: str) -> str | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT device_id FROM mobile_shepherd WHERE instance_id=%s",
                (instance_id,),
            ).fetchone()
        return None if row is None else str(row["device_id"])

    # ---- operation journal ---------------------------------------------------

    def operation(self, operation_id: str) -> Operation | None:
        with self._read() as conn:
            row = conn.execute(
                f"SELECT {_OP_COLUMNS} FROM mobile_operation WHERE operation_id=%s",
                (operation_id,),
            ).fetchone()
        return None if row is None else _operation(row)

    def find_operation(self, kind: OperationKind, key: str) -> Operation | None:
        with self._read() as conn:
            row = conn.execute(
                f"SELECT {_OP_COLUMNS} FROM mobile_operation WHERE kind=%s AND key=%s",
                (kind, key),
            ).fetchone()
        return None if row is None else _operation(row)

    def enqueue(
        self,
        kind: OperationKind,
        device_id: str,
        key: str,
        digest: str,
        target_id: str,
        target_revision: int | None,
        payload: str,
        *,
        status: OperationStatus = "queued",
    ) -> tuple[Operation, bool]:
        """Insert once per ``(kind, key)``; return the row and whether it is new.

        The caller compares ``content_hash`` of an existing row to detect a
        conflicting retry. The row is the durable inbox: it commits before the
        request is acknowledged.
        """
        stamp = self.clock()
        with self._write() as conn:
            row = conn.execute(
                f"SELECT {_OP_COLUMNS} FROM mobile_operation WHERE kind=%s AND key=%s",
                (kind, key),
            ).fetchone()
            if row is not None:
                existing = _operation(row)
                if existing.device_id != device_id:
                    # A resend from the current device takes over the operation
                    # (for example after re-pairing), so it can poll it.
                    conn.execute(
                        "UPDATE mobile_operation SET device_id=%s"
                        " WHERE operation_id=%s",
                        (device_id, existing.operation_id),
                    )
                    existing = replace(existing, device_id=device_id)
                return existing, False
            operation_id = "op_" + uuid.uuid4().hex
            conn.execute(
                f"INSERT INTO mobile_operation ({_OP_COLUMNS})"
                " VALUES (%s,%s,%s,%s,%s,%s,NULL,%s,%s,%s,NULL,%s,%s)",
                (
                    operation_id,
                    kind,
                    device_id,
                    key,
                    digest,
                    status,
                    target_id,
                    target_revision,
                    payload,
                    stamp,
                    stamp,
                ),
            )
        created = self.operation(operation_id)
        assert created is not None
        return created, True

    def adopt(self, operation: Operation, device_id: str) -> Operation:
        """Hand an operation to the device that resent it (for example re-paired)."""
        if operation.device_id == device_id:
            return operation
        with self._write() as conn:
            conn.execute(
                "UPDATE mobile_operation SET device_id=%s WHERE operation_id=%s",
                (device_id, operation.operation_id),
            )
        return replace(operation, device_id=device_id)

    def update_operation(
        self,
        operation_id: str,
        status: OperationStatus,
        *,
        error: str | None = None,
        result: str | None = None,
        drop_payload: bool = False,
    ) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE mobile_operation SET status=%s, error=%s, updated_at=%s,"
                " result=COALESCE(%s, result),"
                " payload=CASE WHEN %s THEN NULL ELSE payload END"
                " WHERE operation_id=%s",
                (status, error, self.clock(), result, drop_payload, operation_id),
            )

    def stopped(self) -> list[Operation]:
        with self._read() as conn:
            rows = conn.execute(
                f"SELECT {_OP_COLUMNS} FROM mobile_operation"
                " WHERE kind='verdict' AND status='failed' AND error='apply_stopped'"
                " ORDER BY row_id"
            ).fetchall()
        return [_operation(row) for row in rows]

    def pending(self, kind: OperationKind) -> list[Operation]:
        with self._read() as conn:
            rows = conn.execute(
                f"SELECT {_OP_COLUMNS} FROM mobile_operation"
                " WHERE kind=%s AND status IN ('queued','applying')"
                " ORDER BY created_at, row_id",
                (kind,),
            ).fetchall()
        return [_operation(row) for row in rows]

    # ---- change feed ---------------------------------------------------------

    def feed_head(self) -> int:
        with self._snapshot() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS seq FROM mobile_feed"
            ).fetchone()
            assert row is not None
            floor = self._meta(conn, "feed_floor")
        return max(int(row["seq"]), int(floor) if floor else 0)

    def feed_current(self) -> dict[tuple[str, str], FeedItem]:
        with self._read() as conn:
            rows = conn.execute(f"SELECT {_FEED_COLUMNS} FROM mobile_feed").fetchall()
        items = [_feed_item(row) for row in rows]
        return {(item.kind, item.resource_id): item for item in items}

    def feed_hidden(self) -> frozenset[str]:
        """Kinds the producer last found handed back to files (not served)."""
        with self._read() as conn:
            value = self._meta(conn, "feed_hidden")
        return frozenset(filter(None, value.split(","))) if value else frozenset()

    def set_feed_hidden(self, kinds: frozenset[str]) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO mobile_meta (key, value) VALUES ('feed_hidden', %s)"
                " ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                (",".join(sorted(kinds)),),
            )

    def feed_record(self, items: list[FeedItem]) -> None:
        """Replace the latest entry of each resource in one transaction.

        Superseded rows are deleted (log compaction), so the feed from cursor 0
        is always a complete, bounded snapshot. The store lock makes sequence
        numbers commit in order, so a reader never skips a lower one.
        """
        if not items:
            return
        with self._write() as conn:
            for item in items:
                conn.execute(
                    "DELETE FROM mobile_feed WHERE kind=%s AND resource_id=%s",
                    (item.kind, item.resource_id),
                )
                conn.execute(
                    "INSERT INTO mobile_feed"
                    " (kind, resource_id, revision, op, digest, body)"
                    " VALUES (%s,%s,%s,%s,%s,%s)",
                    (
                        item.kind,
                        item.resource_id,
                        item.revision,
                        item.op,
                        item.digest,
                        item.body,
                    ),
                )

    def feed_page(self, after: int, limit: int) -> tuple[list[FeedItem], bool]:
        with self._read() as conn:
            rows = conn.execute(
                f"SELECT {_FEED_COLUMNS} FROM mobile_feed"
                " WHERE seq > %s ORDER BY seq LIMIT %s",
                (after, limit + 1),
            ).fetchall()
        items = [_feed_item(row) for row in rows]
        return items[:limit], len(items) > limit

    def checkpoint(self, device_id: str) -> tuple[str, int] | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT epoch, seq FROM mobile_checkpoint WHERE device_id=%s",
                (device_id,),
            ).fetchone()
        return None if row is None else (str(row["epoch"]), int(row["seq"]))

    def set_checkpoint(self, device_id: str, epoch: str, seq: int) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO mobile_checkpoint (device_id, epoch, seq, updated_at)"
                " VALUES (%s,%s,%s,%s) ON CONFLICT (device_id)"
                " DO UPDATE SET epoch=excluded.epoch, updated_at=excluded.updated_at,"
                " seq=CASE WHEN mobile_checkpoint.epoch=excluded.epoch"
                " THEN GREATEST(mobile_checkpoint.seq, excluded.seq)"
                " ELSE excluded.seq END",
                (device_id, epoch, seq, self.clock()),
            )

    # ---- staging records ---------------------------------------------------------

    def stage(self, capture_id: str, device_id: str, sha256: str, size: int) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO mobile_staged"
                " (capture_id, device_id, sha256, size, created_at)"
                " VALUES (%s,%s,%s,%s,%s) ON CONFLICT (capture_id) DO UPDATE"
                " SET device_id=excluded.device_id, sha256=excluded.sha256,"
                " size=excluded.size, created_at=excluded.created_at",
                (capture_id, device_id, sha256, size, self.clock()),
            )

    def staged(self, capture_id: str) -> tuple[str, str, int] | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT device_id, sha256, size FROM mobile_staged WHERE capture_id=%s",
                (capture_id,),
            ).fetchone()
        if row is None:
            return None
        return (str(row["device_id"]), str(row["sha256"]), int(row["size"]))

    def unstage(self, capture_id: str) -> None:
        with self._write() as conn:
            conn.execute("DELETE FROM mobile_staged WHERE capture_id=%s", (capture_id,))

    def expired_staged(self, older_than: str) -> list[str]:
        """Staged captures created before the ISO timestamp ``older_than``."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT capture_id FROM mobile_staged WHERE created_at < %s"
                ' ORDER BY capture_id COLLATE "C"',
                (datetime.fromisoformat(older_than),),
            ).fetchall()
        return [str(row["capture_id"]) for row in rows]

    # ---- transports ----------------------------------------------------------

    def recorded_transport(self, feature: str) -> str | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT transport FROM mobile_transport WHERE feature=%s", (feature,)
            ).fetchone()
        return None if row is None else str(row["transport"])

    def record_transport(self, feature: str, transport: str) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO mobile_transport (feature, transport, changed_at)"
                " VALUES (%s,%s,%s) ON CONFLICT (feature) DO UPDATE"
                " SET transport=excluded.transport, changed_at=excluded.changed_at",
                (feature, transport, self.clock()),
            )


def canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
