-- Live schema of state/summary.sqlite3 (user_version 0); rows are synthesized by tests.

CREATE TABLE packages (id TEXT, revision INTEGER, package TEXT NOT NULL, script TEXT NOT NULL, PRIMARY KEY(id, revision));

CREATE TABLE reviews (id TEXT, revision INTEGER, verdict TEXT NOT NULL, prepared TEXT NOT NULL, stage TEXT NOT NULL, PRIMARY KEY(id, revision));

CREATE TABLE source_times (id TEXT PRIMARY KEY, occurred_at TEXT NOT NULL, is_fallback INTEGER NOT NULL DEFAULT 1);

CREATE TABLE contacts (id TEXT PRIMARY KEY, name TEXT NOT NULL);

CREATE TABLE superseded (source_id TEXT PRIMARY KEY, by_source_id TEXT NOT NULL);

CREATE TABLE pending_projections (id TEXT, revision INTEGER, package TEXT NOT NULL, PRIMARY KEY(id, revision));

PRAGMA user_version = 0;
