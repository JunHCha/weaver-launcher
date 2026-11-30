-- Live schema of state/proposals.sqlite3 (user_version 0); rows are synthesized by tests.

CREATE TABLE location_proposals (fingerprint TEXT PRIMARY KEY, proposal_id TEXT NOT NULL UNIQUE, status TEXT NOT NULL, updated_at TEXT NOT NULL, payload TEXT NOT NULL);

PRAGMA user_version = 0;
