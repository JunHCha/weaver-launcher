-- Live schema of state/runtime.sqlite3 (user_version 0); rows are synthesized by tests.

CREATE TABLE sources (
        source_id TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        error_class TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        contract_failures INTEGER NOT NULL DEFAULT 0,
        next_attempt_at REAL,
        updated_at TEXT NOT NULL
    , timeout_failures INTEGER NOT NULL DEFAULT 0);

CREATE TABLE batch_fallback (
        source_id TEXT PRIMARY KEY
    );

CREATE TABLE batch_daily (
        day TEXT PRIMARY KEY, consecutive_failures INTEGER NOT NULL
    );

PRAGMA user_version = 0;
