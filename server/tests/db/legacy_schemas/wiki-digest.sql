-- Live schema of state/wiki-digest.sqlite3 (user_version 0); rows are synthesized by tests.

CREATE TABLE pages (path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL);

CREATE TABLE bookmark (id INTEGER PRIMARY KEY CHECK (id=1), seq INTEGER NOT NULL);

CREATE TABLE generations (path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, result TEXT NOT NULL);

CREATE TABLE summaries (path TEXT PRIMARY KEY, text TEXT NOT NULL);

CREATE TABLE cards (day TEXT NOT NULL, key TEXT NOT NULL, headline TEXT NOT NULL, bullets TEXT NOT NULL, thread_ids TEXT NOT NULL, PRIMARY KEY (day, key));

PRAGMA user_version = 0;
