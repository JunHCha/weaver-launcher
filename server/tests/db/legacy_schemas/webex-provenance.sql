-- Live schema of state/webex-provenance.sqlite3 (user_version 0); rows are synthesized by tests.

CREATE TABLE provenance (source_id TEXT PRIMARY KEY, body TEXT NOT NULL);

PRAGMA user_version = 0;
