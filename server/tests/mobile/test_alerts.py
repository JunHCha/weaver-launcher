"""Alert HTTP envelope/receipt contract; dismiss lives only in the phone DB."""

from datetime import timedelta

import pytest
from server.tests.alert.test_delivery import alert

from weaver.alert import AlertHistory
from weaver.alert.history import AlertBodyExpired
from weaver.api.app import build_api
from weaver.config import ConfigError, MobileSettings
from weaver.work.assemble import build_services
from weaver.work.followups import alert_retention

from .helpers import Harness

BASE = "/mobile/v1/alerts"


def retain(h, now=None):
    """One ``alert.retention`` job, as the worker runs it every hour."""
    handler = alert_retention(
        h.database, h.config.mobile.alert_body_days, (lambda: now) if now else None
    )
    commit = handler(None)
    with h.database.uow() as uow:
        commit(uow)


def seed(h):
    history = AlertHistory(h.database)
    body = alert()
    history.stage(body, "thr_1")
    history.projected(body.alert_id)
    return history, body


def test_leftover_alert_files_of_the_removed_files_transport_are_ignored(
    databases, tmp_path
):
    h = Harness(databases, tmp_path)
    folder = tmp_path / "sync" / "proposals"
    folder.mkdir(parents=True)
    leftover = alert()
    files = {
        folder / "alert_invalid.json": "invalid JSON",
        folder / f"alert_{leftover.alert_id}.json": leftover.model_dump_json(),
    }
    for path, text in files.items():
        path.write_text(text)
    build_services(
        h.config, database=h.database, environ={}
    )  # construct only; never invoke an LLM
    api = build_api(h.config, h.database)
    api.tailnet(h.whois)
    api.collector(("127.0.0.1", 8788))
    retain(h)
    assert {path: path.read_text() for path in folder.iterdir()} == files
    headers = h.pair("review")
    assert h.client.get(BASE, headers=headers).json()["items"] == []


def test_receipt_is_device_specific_durable_and_not_dismiss(databases, tmp_path):
    h = Harness(databases, tmp_path)
    one, two = h.pair("review"), h.pair("review")
    history, body = seed(h)
    listed = h.client.get(BASE, headers=one)
    assert listed.status_code == 200
    assert listed.json() == {
        "items": [
            body.model_dump(mode="json") | {"created_at": "2026-11-07T03:00:00Z"}
        ],
        "next_cursor": None,
    }
    url = f"{BASE}/{body.alert_id}"
    fetched = h.client.get(url, headers=one)
    assert fetched.json() == listed.json()["items"][0]
    assert fetched.headers["etag"]
    for _ in range(2):
        ack = h.client.put(url + "/ack", headers=one)
        assert ack.status_code == 200
        assert ack.json() == {"alert_id": body.alert_id, "state": "received"}
    assert h.client.get(BASE, headers=one).json()["items"] == []
    assert len(h.client.get(BASE, headers=two).json()["items"]) == 1
    assert history.body(body.alert_id) == body
    assert h.client.get(url, headers=one).status_code == 200
    assert AlertHistory(h.database).bodies() == [body]
    # Revocation/re-pairing creates a new device identity, never inherits an ack.
    h.store.revoke(h.device.device_id)
    assert h.client.get(BASE, headers=two).status_code == 401
    repaired = h.pair("review")
    assert len(h.client.get(BASE, headers=repaired).json()["items"]) == 1
    # Another server's DB never inherits a receipt with the same alert ID.
    other = Harness(databases, tmp_path / "other")
    other_headers = other.pair("review")
    seed(other)
    assert other.store.server_id != h.store.server_id
    assert len(other.client.get(BASE, headers=other_headers).json()["items"]) == 1


def test_changed_wiki_alert_is_redelivered_and_old_receipt_cannot_hide_it(
    databases, tmp_path
):
    h = Harness(databases, tmp_path)
    headers = h.pair("review")
    history = AlertHistory(h.database)
    first = alert().model_copy(
        update={
            "package_id": "wiki:123",
            "thread_id": "wiki-overwrite",
            "subject_title": "사람별 연락",
            "subject_kind": "wiki_page",
            "wiki_path": "Weaver/사람별 연락.md",
        }
    )
    history.stage_wiki(first)
    url = f"{BASE}/{first.alert_id}"
    assert h.client.put(url + "/ack?occurrences=1", headers=headers).status_code == 200
    second = first.model_copy(update={"alert_id": "alt_01ARZ3NDEKTSV4RRFFQ69G5FA1"})
    history.stage_wiki(second)
    assert history.stage_wiki(second).occurrences == 2
    assert h.client.put(url + "/ack?occurrences=1", headers=headers).status_code == 409
    assert h.client.get(BASE, headers=headers).json()["items"][0]["occurrences"] == 2
    assert h.client.put(url + "/seen?occurrences=1", headers=headers).status_code == 409
    assert h.client.put(url + "/seen?occurrences=2", headers=headers).status_code == 200


def test_purging_alert_history_removes_its_wiki_event_mappings(database):
    history = AlertHistory(database)
    first = alert().model_copy(
        update={"package_id": "wiki:123", "thread_id": "wiki-overwrite"}
    )
    second = first.model_copy(update={"alert_id": "alt_01ARZ3NDEKTSV4RRFFQ69G5FA1"})
    history.stage_wiki(first)
    history.stage_wiki(second)
    assert history.see_wiki(first.alert_id, 2)
    with database.connection() as db, db.transaction():
        db.execute("DELETE FROM alert_delivery WHERE alert_id=%s", (first.alert_id,))
        db.execute("DELETE FROM alert_log WHERE alert_id=%s", (first.alert_id,))
        assert db.execute("SELECT COUNT(*) AS n FROM alert_wiki_event").fetchone() == {
            "n": 0
        }
        assert db.execute("SELECT COUNT(*) AS n FROM alert_wiki_seen").fetchone() == {
            "n": 0
        }


def test_unseen_wiki_alert_survives_receipt_retention(databases, tmp_path):
    h = Harness(databases, tmp_path)
    h.pair("review")
    history = AlertHistory(h.database)
    item = alert().model_copy(
        update={"package_id": "wiki:123", "thread_id": "wiki-overwrite"}
    )
    history.stage_wiki(item)
    history.projected(item.alert_id)
    history.ack(h.device.device_id, item.alert_id, item.created_at)
    assert (
        history.collect(1, [h.device.device_id], item.created_at + timedelta(days=90))
        == 0
    )
    assert history.body(item.alert_id) == item


def test_scope_route_and_unknown_alert(databases, tmp_path):
    h = Harness(databases, tmp_path)
    for scopes in (("capture",), ("read",), ("action",)):
        headers = h.pair(*scopes)
        for method, suffix in (
            ("get", ""),
            ("get", "/unknown"),
            ("put", "/unknown/ack"),
        ):
            assert (
                getattr(h.client, method)(BASE + suffix, headers=headers).status_code
                == 403
            )
    headers = h.pair("review")
    assert h.client.get(BASE + "/unknown", headers=headers).status_code == 404
    assert h.client.put(BASE + "/unknown/ack", headers=headers).status_code == 404


def test_alerts_are_served_over_http_without_an_opt_in(databases, tmp_path):
    h = Harness(databases, tmp_path)
    headers = h.pair("review")
    caps = h.client.get("/mobile/v1/capabilities", headers=headers).json()
    assert caps["transports"]["alert"] == "http"
    assert caps["schema_versions"]["alert"] == 2
    assert caps["features"]["alerts"] is True
    assert h.client.get(BASE, headers=headers).status_code == 200


@pytest.mark.parametrize("value", [0, -1, True, 1.5, "30"])
def test_retention_validation(value):
    with pytest.raises(ConfigError, match="mobile.alert_body_days"):
        MobileSettings(alert_body_days=value)


def test_retention_toml(databases, tmp_path):
    assert MobileSettings().alert_body_days == 30
    h = Harness(databases, tmp_path, "alert_body_days = 45\n")
    assert h.config.mobile.alert_body_days == 45


def test_expired_body_and_ack_are_gone_for_existing_and_new_devices(
    databases, tmp_path
):
    h = Harness(databases, tmp_path)
    headers = h.pair("review")
    device = h.device.device_id
    history, body = seed(h)
    history.ack(device, body.alert_id, body.created_at)
    assert history.collect(30, [device], body.created_at + timedelta(days=31)) == 1
    new_headers = h.pair("review")
    for who in (headers, new_headers):
        assert h.client.get(BASE, headers=who).json()["items"] == []
        for method, suffix in (("get", ""), ("put", "/ack")):
            response = getattr(h.client, method)(
                f"{BASE}/{body.alert_id}{suffix}", headers=who
            )
            assert response.status_code == 410
            assert response.json()["code"] == "alert_body_expired"
            unknown = getattr(h.client, method)(f"{BASE}/unknown{suffix}", headers=who)
            assert unknown.status_code == 404
            assert unknown.json()["code"] == "alert_not_found"
    with h.database.connection() as db:
        assert db.execute("SELECT count(*) AS n FROM alert_ack").fetchone() == {"n": 1}


def test_alert_retention_collects_only_bodies_received_by_active_reviewers(
    databases, tmp_path
):
    h = Harness(databases, tmp_path)
    history, body = seed(h)
    h.pair("review")
    recipient = h.device.device_id
    h.pair("read")  # read-only devices are not Alert recipients
    h.pair("review")
    revoked = h.device.device_id
    h.store.revoke(revoked)
    now = body.created_at + timedelta(days=100)
    retain(h, now)
    assert history.body(body.alert_id) == body  # no receipt, however old
    history.ack(recipient, body.alert_id, now - timedelta(days=31))
    retain(h, now)
    with pytest.raises(AlertBodyExpired):
        history.body(body.alert_id)
    assert history.issued(body.alert_id)
