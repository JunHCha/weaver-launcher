-- Live schema of state/mobile.sqlite3 (user_version 0); rows are synthesized by tests.

CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE devices (
                    device_id TEXT PRIMARY KEY, label TEXT NOT NULL,
                    node_id TEXT NOT NULL, login_name TEXT,
                    token_hash TEXT NOT NULL UNIQUE, scopes TEXT NOT NULL,
                    executor INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL, revoked_at TEXT);

CREATE TABLE operations (
                    operation_id TEXT PRIMARY KEY, kind TEXT NOT NULL,
                    device_id TEXT NOT NULL, key TEXT NOT NULL,
                    content_hash TEXT NOT NULL, status TEXT NOT NULL,
                    error TEXT, target_id TEXT NOT NULL, target_revision INTEGER,
                    payload TEXT, result TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    UNIQUE (kind, key));

CREATE TABLE feed (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
                    resource_id TEXT NOT NULL, revision INTEGER, op TEXT NOT NULL,
                    digest TEXT NOT NULL, body TEXT);

CREATE UNIQUE INDEX feed_resource
                    ON feed (kind, resource_id);

CREATE TABLE checkpoints (
                    device_id TEXT PRIMARY KEY, epoch TEXT NOT NULL,
                    seq INTEGER NOT NULL, updated_at TEXT NOT NULL);

CREATE TABLE transports (
                    feature TEXT PRIMARY KEY, transport TEXT NOT NULL,
                    changed_at TEXT NOT NULL);

CREATE TABLE staged (
                    capture_id TEXT PRIMARY KEY, device_id TEXT NOT NULL,
                    sha256 TEXT NOT NULL, size INTEGER NOT NULL,
                    created_at TEXT NOT NULL);

CREATE TABLE shepherds (
                    instance_id TEXT PRIMARY KEY, device_id TEXT NOT NULL UNIQUE,
                    transport TEXT NOT NULL);

PRAGMA user_version = 0;
