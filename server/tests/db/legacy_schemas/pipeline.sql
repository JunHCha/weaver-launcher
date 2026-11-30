-- Live schema of state/pipeline.sqlite3 (user_version 0); rows are synthesized by tests.

CREATE TABLE items (source_id TEXT PRIMARY KEY, payload TEXT NOT NULL);

CREATE TABLE revision_floors (source_id TEXT PRIMARY KEY, revision INTEGER NOT NULL);

PRAGMA user_version = 0;
