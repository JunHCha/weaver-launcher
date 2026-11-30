-- Live schema of archive/index.sqlite3 (user_version 2); rows are synthesized by tests.

CREATE TABLE sources (
        source_id TEXT PRIMARY KEY,
        sha256 TEXT NOT NULL UNIQUE,
        payload_ref TEXT NOT NULL,
        source_json TEXT NOT NULL
    );

CREATE TABLE captures (
        seq INTEGER PRIMARY KEY,
        capture_id TEXT NOT NULL UNIQUE,
        source_id TEXT NOT NULL REFERENCES sources(source_id),
        sha256 TEXT NOT NULL,
        manifest_json TEXT NOT NULL,
        receipt_json TEXT NOT NULL
    , capture_host TEXT);

CREATE INDEX captures_by_source ON captures(source_id, seq);

PRAGMA user_version = 2;
