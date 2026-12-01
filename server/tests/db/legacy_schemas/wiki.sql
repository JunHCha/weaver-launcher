-- Live schema of state/wiki.sqlite3 (user_version 0); rows are synthesized by tests.

CREATE TABLE page_ids (path TEXT PRIMARY KEY, id TEXT UNIQUE NOT NULL);

CREATE TABLE pages (path TEXT PRIMARY KEY, content BLOB NOT NULL, rev TEXT NOT NULL, readonly INTEGER NOT NULL, candidate TEXT, since REAL, mtime REAL);

CREATE TABLE pending (rev TEXT PRIMARY KEY, payload TEXT NOT NULL);

CREATE TABLE human_edits (rev TEXT PRIMARY KEY, payload TEXT NOT NULL);

CREATE TABLE binding (vault TEXT NOT NULL, folder TEXT NOT NULL);

PRAGMA user_version = 0;
