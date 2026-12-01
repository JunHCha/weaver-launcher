-- Live schema of state/spinner.sqlite3 (user_version 0); rows are synthesized by tests.

CREATE TABLE results (
                    source_id TEXT NOT NULL, version TEXT NOT NULL,
                    source TEXT NOT NULL, parsed TEXT, thread TEXT,
                    PRIMARY KEY(source_id, version)
                );

CREATE TABLE attempts (
                    id INTEGER PRIMARY KEY, source_id TEXT NOT NULL,
                    version TEXT NOT NULL, attempt INTEGER NOT NULL,
                    stage TEXT NOT NULL, status TEXT NOT NULL,
                    error_class TEXT, elapsed_seconds REAL
                );

PRAGMA user_version = 0;
