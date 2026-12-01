"""Durable record of published alerts (``alert_*`` tables in PostgreSQL).

The phone deletes alert files it has dismissed or resolved, so file presence
cannot prevent repeats; this history does. History rows are never deleted.
Delivery bodies and per-device receipt acks are stored separately; an ack is
never a local dismiss.
"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from weaver.db.store import Store
from weaver.schema import Alert


class AlertBodyExpired(ValueError):
    """The delivery ID exists, but its retained body has expired."""


class AlertRevisionChanged(ValueError):
    """The acknowledged revision is no longer current."""


_LOG = "INSERT INTO alert_log (alert_id, package_id, thread_id, basis, created_at)"


class AlertHistory(Store):
    lock_name = "alert"

    def issued(self, alert_id: str) -> bool:
        with self._read() as conn:
            row = conn.execute(
                "SELECT 1 FROM alert_log WHERE alert_id=%s", (alert_id,)
            ).fetchone()
        return row is not None

    def count(self, package_id: str) -> int:
        with self._read() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM alert_log WHERE package_id=%s",
                (package_id,),
            ).fetchone()
        assert row is not None
        return int(row["n"])

    def record(self, alert: Alert, basis: str) -> None:
        """Idempotent: a repeated record keeps the first row."""
        with self._write() as conn:
            conn.execute(
                _LOG + " VALUES (%s,%s,%s,%s,%s) ON CONFLICT (alert_id) DO NOTHING",
                (
                    alert.alert_id,
                    alert.package_id,
                    alert.thread_id,
                    basis,
                    alert.created_at,
                ),
            )

    def basis(self, alert_id: str) -> str | None:
        """Fabric Thread ID of the approved schedule the alert says may change."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT basis FROM alert_log WHERE alert_id=%s", (alert_id,)
            ).fetchone()
        return None if row is None else str(row["basis"])

    def stage(self, alert: Alert, basis: str, *, projected: bool = False) -> None:
        """Commit body, history and pending publication together, before any delivery.

        Conflicting IDs retain the original body and the caller's file for diagnosis.
        A history-only ID is never synthesized; only an actual body may fill it.
        """
        body = alert.model_dump_json()
        with self._write() as conn:
            row = conn.execute(
                "SELECT body FROM alert_delivery WHERE alert_id=%s", (alert.alert_id,)
            ).fetchone()
            if row is not None:
                if row["body"] is None:
                    conn.execute(
                        "UPDATE alert_delivery SET body=%s, projected=%s"
                        " WHERE alert_id=%s",
                        (body, projected, alert.alert_id),
                    )
                    return
                if row["body"] != body:
                    raise ValueError("alert_body_conflict")
                return
            conn.execute(
                _LOG + " VALUES (%s,%s,%s,%s,%s) ON CONFLICT (alert_id) DO NOTHING",
                (
                    alert.alert_id,
                    alert.package_id,
                    alert.thread_id,
                    basis,
                    alert.created_at,
                ),
            )
            conn.execute(
                "INSERT INTO alert_delivery (alert_id, body, projected)"
                " VALUES (%s,%s,%s)",
                (alert.alert_id, body, projected),
            )

    def stage_wiki(self, event: Alert) -> Alert:
        """Merge one independently identified edit into the open page alert."""
        with self._write() as conn:
            prior = conn.execute(
                "SELECT alert_id FROM alert_wiki_event WHERE event_id=%s",
                (event.alert_id,),
            ).fetchone()
            if prior:
                row = conn.execute(
                    "SELECT body FROM alert_delivery WHERE alert_id=%s",
                    (prior["alert_id"],),
                ).fetchone()
                if row is None or row["body"] is None:
                    raise AlertBodyExpired(str(prior["alert_id"]))
                return Alert.model_validate_json(row["body"])
            row = conn.execute(
                "SELECT d.body FROM alert_log l JOIN alert_delivery d USING (alert_id)"
                " WHERE l.package_id=%s AND l.thread_id=%s AND d.body IS NOT NULL"
                " AND NOT EXISTS (SELECT 1 FROM alert_wiki_seen s"
                " WHERE s.alert_id=l.alert_id)"
                " ORDER BY l.row_id DESC LIMIT 1",
                (event.package_id, event.thread_id),
            ).fetchone()
            if row:
                old = Alert.model_validate_json(row["body"])
                updated = old.model_copy(
                    update={
                        "occurrences": old.occurrences + 1,
                        "last_at": max(old.last_at or old.created_at, event.created_at),
                        "subject_title": old.subject_title or event.subject_title,
                        "subject_kind": old.subject_kind or event.subject_kind,
                        "wiki_path": old.wiki_path or event.wiki_path,
                        "message": event.message,
                    }
                )
                conn.execute(
                    "UPDATE alert_delivery SET body=%s, projected=false"
                    " WHERE alert_id=%s",
                    (updated.model_dump_json(), old.alert_id),
                )
                conn.execute("DELETE FROM alert_ack WHERE alert_id=%s", (old.alert_id,))
            else:
                updated = event
                conn.execute(
                    _LOG + " VALUES (%s,%s,%s,%s,%s)",
                    (
                        event.alert_id,
                        event.package_id,
                        event.thread_id,
                        event.package_id,
                        event.created_at,
                    ),
                )
                conn.execute(
                    "INSERT INTO alert_delivery (alert_id, body, projected)"
                    " VALUES (%s,%s,false)",
                    (event.alert_id, event.model_dump_json()),
                )
            conn.execute(
                "INSERT INTO alert_wiki_event (event_id, alert_id) VALUES (%s,%s)",
                (event.alert_id, updated.alert_id),
            )
            return updated

    def see_wiki(self, alert_id: str, occurrences: int) -> bool:
        """Close only the revision the phone actually displayed."""
        with self._write() as conn:
            row = conn.execute(
                "SELECT body FROM alert_delivery WHERE alert_id=%s", (alert_id,)
            ).fetchone()
            if row is None or row["body"] is None:
                return False
            alert = Alert.model_validate_json(row["body"])
            if alert.thread_id != "wiki-overwrite" or alert.occurrences != occurrences:
                return False
            conn.execute(
                "INSERT INTO alert_wiki_seen (alert_id) VALUES (%s)"
                " ON CONFLICT (alert_id) DO NOTHING",
                (alert_id,),
            )
            return True

    def body(self, alert_id: str) -> Alert | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT body FROM alert_delivery WHERE alert_id=%s", (alert_id,)
            ).fetchone()
        if row is not None and row["body"] is None:
            raise AlertBodyExpired(alert_id)
        return None if row is None else Alert.model_validate_json(row["body"])

    def delivery_ids(self) -> tuple[list[str], list[str]]:
        """Alert IDs whose body is retained, and those whose body has expired."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT alert_id, body IS NULL AS expired FROM alert_delivery"
                ' ORDER BY alert_id COLLATE "C"'
            ).fetchall()
        return (
            [str(row["alert_id"]) for row in rows if not row["expired"]],
            [str(row["alert_id"]) for row in rows if row["expired"]],
        )

    def expired_count(self) -> int:
        with self._read() as conn:
            row = conn.execute(
                "SELECT count(*) AS n FROM alert_delivery WHERE body IS NULL"
            ).fetchone()
        assert row is not None
        return int(row["n"])

    def waiting_devices(self, devices: Sequence[str]) -> int:
        """Active recipients still missing at least one retained Alert receipt."""
        with self._read() as conn:
            return sum(
                bool(
                    conn.execute(
                        "SELECT 1 FROM alert_delivery d WHERE d.body IS NOT NULL"
                        " AND NOT EXISTS (SELECT 1 FROM alert_ack a"
                        " WHERE a.alert_id=d.alert_id AND a.device_id=%s) LIMIT 1",
                        (device,),
                    ).fetchone()
                )
                for device in devices
            )

    def bodies(
        self, *, pending: bool = False, device_id: str | None = None
    ) -> list[Alert]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT d.body FROM alert_delivery d WHERE d.body IS NOT NULL"
                + (" AND NOT d.projected" if pending else "")
                + (
                    " AND NOT EXISTS (SELECT 1 FROM alert_ack a WHERE "
                    "a.alert_id=d.alert_id AND a.device_id=%s)"
                    if device_id
                    else ""
                )
                + ' ORDER BY d.alert_id COLLATE "C"',
                (device_id,) if device_id else (),
            ).fetchall()
        return [Alert.model_validate_json(row["body"]) for row in rows]

    def projected(self, alert_id: str) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE alert_delivery SET projected=true WHERE alert_id=%s",
                (alert_id,),
            )

    def ack(
        self,
        device_id: str,
        alert_id: str,
        now: datetime,
        occurrences: int | None = None,
    ) -> bool:
        """Idempotent receipt only; retain the body and other devices' delivery."""
        with self._write() as conn:
            row = conn.execute(
                "SELECT body FROM alert_delivery WHERE alert_id=%s", (alert_id,)
            ).fetchone()
            if row is None:
                return False
            if row["body"] is None:
                raise AlertBodyExpired(alert_id)
            if (
                occurrences is not None
                and Alert.model_validate_json(row["body"]).occurrences != occurrences
            ):
                raise AlertRevisionChanged("alert_revision_changed")
            conn.execute(
                "INSERT INTO alert_ack (device_id, alert_id, received_at)"
                " VALUES (%s,%s,%s) ON CONFLICT (device_id, alert_id) DO NOTHING",
                (device_id, alert_id, now.astimezone(UTC)),
            )
        return True

    def collect(self, days: int | None, devices: Sequence[str], now: datetime) -> int:
        """Expire bodies only after *every* current recipient acknowledged them.

        No recipient/ack means indefinite retention. History and acks survive GC.
        Call only in HTTP mode: files have no receipt-ack protocol.
        """
        if days is None or not devices:
            return 0
        cutoff = now.astimezone(UTC) - timedelta(days=days)
        removed = 0
        with self._write() as conn:
            rows = conn.execute(
                "SELECT d.alert_id FROM alert_delivery d"
                " JOIN alert_log l USING (alert_id)"
                " WHERE d.body IS NOT NULL AND d.projected AND"
                " (l.thread_id != 'wiki-overwrite' OR EXISTS"
                " (SELECT 1 FROM alert_wiki_seen s WHERE s.alert_id=d.alert_id))"
            ).fetchall()
            for row in rows:
                alert_id = row["alert_id"]
                receipts = {
                    ack["device_id"]: ack["received_at"]
                    for ack in conn.execute(
                        "SELECT device_id, received_at FROM alert_ack"
                        " WHERE alert_id=%s",
                        (alert_id,),
                    ).fetchall()
                }
                if all(
                    device in receipts and receipts[device] <= cutoff
                    for device in devices
                ):
                    conn.execute(
                        "UPDATE alert_delivery SET body=NULL WHERE alert_id=%s",
                        (alert_id,),
                    )
                    removed += 1
        return removed
