-- Live schema of state/action-outbox.sqlite3 (user_version 0); rows are synthesized by tests.

CREATE TABLE actions (
        action_id TEXT PRIMARY KEY,
        idempotency_key TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        source_id TEXT NOT NULL,
        input_version INTEGER NOT NULL,
        payload TEXT NOT NULL,
        lineage TEXT NOT NULL,
        position INTEGER NOT NULL,
        status TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at REAL,
        error TEXT,
        external_id TEXT,
        UNIQUE (lineage, position)
    );

CREATE TABLE meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL);

PRAGMA user_version = 0;
