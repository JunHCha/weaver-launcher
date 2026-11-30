-- Live schema of state/wiki-checkbox.sqlite3 (user_version 0); rows are synthesized by tests.

CREATE TABLE discard_alerts (path TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY (path, digest));

CREATE TABLE rendered_done (block TEXT PRIMARY KEY);

PRAGMA user_version = 0;
