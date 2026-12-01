"""Alert bodies are staged once and delivered over HTTP, surviving crashes.

A detected alert's body and history commit together. Delivery only marks a
staged body as published, so a crash before that mark replays the same body,
never a different one, and a published alert is not detected again. One
failing delivery does not stop the others. Bodies are kept until every active
review device has acknowledged them for the retention period. Synthetic data
only; no vault or model.
"""

from datetime import timedelta

import psycopg
import pytest

from weaver.alert import AlertHistory, ScheduleAlertDetector
from weaver.alert.delivery import AlertDelivery
from weaver.alert.history import AlertBodyExpired
from weaver.runtime.summary import ObservationPublisher
from weaver.schema import Alert

from .test_detector import NOW, PKG, SEOUL, at, schedule


def alert(index=0):
    return Alert(
        schema_version=2,
        alert_id=f"alt_01ARZ3NDEKTSV4RRFFQ69G5FA{index}",
        package_id=PKG,
        thread_id="thr_2",
        message="합성 일정 알림",
        created_at=NOW,
    )


def test_body_and_history_commit_atomically(database):
    history = AlertHistory(database)
    with database.connection() as db:
        db.execute(
            "CREATE FUNCTION fail_delivery() RETURNS trigger LANGUAGE plpgsql"
            " AS $$ BEGIN RAISE EXCEPTION 'simulated crash'; END $$"
        )
        db.execute(
            "CREATE TRIGGER fail_delivery BEFORE INSERT ON alert_delivery"
            " FOR EACH ROW EXECUTE FUNCTION fail_delivery()"
        )
    with pytest.raises(psycopg.Error):
        history.stage(alert(), "thr_1")
    assert not history.issued(alert().alert_id)
    assert history.body(alert().alert_id) is None


def test_a_crash_before_delivery_replays_the_first_body(database):
    delivery = AlertDelivery(database)

    def detector():
        return ScheduleAlertDetector(
            AlertHistory(database),
            timezone=SEOUL,
            clock=lambda: NOW,
        )

    first = detector()
    old, new = schedule(1, at(10)), schedule(2, at(10, 17))
    [body] = first.detect(PKG, [new], [old, new])
    # Crash after the atomic history/body commit, before delivery.
    assert delivery.history.issued(body.alert_id)
    assert detector().pending() == [body]
    restarted = detector()
    for item in restarted.pending():
        delivery.publish_alert(item)
        # Crash after delivery, before the published marker.
        assert detector().pending() == [body]
        assert AlertDelivery(database).history.body(body.alert_id) == body
        restarted.published(item)
    assert detector().detect(PKG, [new], [old, new]) == []
    assert detector().pending() == []
    assert delivery.history.bodies(device_id="new-phone") == [body]


def test_an_unstaged_body_is_never_delivered(database):
    delivery = AlertDelivery(database)
    staged = alert()
    delivery.history.stage(staged, "thr_1")
    with pytest.raises(ValueError, match="alert_not_staged"):
        delivery.publish_alert(staged.model_copy(update={"message": "다른 본문"}))
    with pytest.raises(ValueError, match="alert_not_staged"):
        delivery.publish_alert(alert(1))


def test_retention_requires_every_device_ack_and_preserves_history(database):
    history = AlertHistory(database)
    body = alert()
    history.stage(body, "thr_1")
    history.projected(body.alert_id)
    later = NOW + timedelta(days=100)
    assert history.collect(1, ["one", "two"], later) == 0
    history.ack("one", body.alert_id, NOW)
    assert history.collect(1, ["one", "two"], later) == 0
    history.ack("two", body.alert_id, later)
    assert history.collect(1, ["one", "two"], later) == 0
    assert history.collect(30, ["one", "two"], later + timedelta(days=29)) == 0
    # Creation and the first receipt are old; the last active receipt starts TTL.
    assert history.collect(30, ["one", "two"], later + timedelta(days=30)) == 1
    with pytest.raises(AlertBodyExpired):
        history.body(body.alert_id)
    with database.connection() as db:
        assert db.execute("SELECT count(*) AS n FROM alert_ack").fetchone() == {"n": 2}
    assert history.issued(body.alert_id)


def test_retention_without_recipients_or_policy_keeps_body(database):
    history = AlertHistory(database)
    body = alert()
    history.stage(body, "thr_1")
    history.projected(body.alert_id)
    later = NOW + timedelta(days=100)
    history.ack("one", body.alert_id, NOW)
    history.ack("two", body.alert_id, later)
    assert history.collect(None, ["one", "two"], later + timedelta(days=2)) == 0
    assert history.collect(1, [], later + timedelta(days=2)) == 0
    assert history.collect(1, ["one", "two"], later + timedelta(days=2)) == 1
    with pytest.raises(AlertBodyExpired):
        history.body(body.alert_id)
    assert history.issued(body.alert_id)
    assert history.basis(body.alert_id) == "thr_1"
    with pytest.raises(AlertBodyExpired):
        history.ack("one", body.alert_id, later)


def test_pending_publication_replays_without_current_domain_candidates(database):
    delivery = AlertDelivery(database)
    body = alert()
    delivery.history.stage(body, "thr_1")
    detector = ScheduleAlertDetector(delivery.history, timezone=SEOUL)
    publisher = ObservationPublisher(None, None, (detector, delivery))
    publisher._alert([], [])
    assert delivery.history.bodies(pending=True) == []
    assert delivery.history.bodies(device_id="new-phone") == [body]
    publisher._alert([], [])
    assert delivery.history.bodies(device_id="new-phone") == [body]


def test_recovery_continues_after_one_failed_delivery(database, caplog):
    delivery = AlertDelivery(database)
    bad, good = alert(), alert(1)
    for body in (bad, good):
        delivery.history.stage(body, "thr_1")

    class Sink:
        def publish_alert(self, alert):
            if alert.alert_id == bad.alert_id:
                raise OSError("synthetic delivery failure")
            delivery.publish_alert(alert)

    detector = ScheduleAlertDetector(delivery.history, timezone=SEOUL)
    ObservationPublisher(None, None, (detector, Sink()))._alert([], [])
    assert delivery.history.bodies(pending=True) == [bad]
    assert bad.alert_id in caplog.text
