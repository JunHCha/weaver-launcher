-- Live schema of state/alerts.sqlite3 (user_version 0); rows are synthesized by tests.

CREATE TABLE alert_log (alert_id TEXT PRIMARY KEY, package_id TEXT NOT NULL, thread_id TEXT NOT NULL, basis TEXT NOT NULL, created_at TEXT NOT NULL);

CREATE TABLE alert_delivery (alert_id TEXT PRIMARY KEY REFERENCES alert_log(alert_id), body TEXT, projected INTEGER NOT NULL DEFAULT 0);

CREATE TABLE alert_ack (device_id TEXT NOT NULL, alert_id TEXT NOT NULL, received_at TEXT NOT NULL, PRIMARY KEY(device_id, alert_id));

CREATE TABLE wiki_alert_events (event_id TEXT PRIMARY KEY, alert_id TEXT NOT NULL);

CREATE TABLE wiki_alert_seen (alert_id TEXT PRIMARY KEY);

CREATE TRIGGER alert_log_wiki_cleanup AFTER DELETE ON alert_log BEGIN DELETE FROM wiki_alert_events WHERE alert_id=OLD.alert_id; DELETE FROM wiki_alert_seen WHERE alert_id=OLD.alert_id; END;

PRAGMA user_version = 0;
