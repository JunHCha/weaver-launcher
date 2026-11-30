-- Live schema of state/reextract.sqlite3 (user_version 0); rows are synthesized by tests.

CREATE TABLE plans (key TEXT PRIMARY KEY, payload TEXT NOT NULL, done INTEGER NOT NULL);

CREATE TABLE runs (id TEXT PRIMARY KEY, checkpoint TEXT NOT NULL);

PRAGMA user_version = 0;
