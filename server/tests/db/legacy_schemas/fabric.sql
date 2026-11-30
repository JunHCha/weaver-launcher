-- Live schema of state/fabric.sqlite3 (user_version 2); rows are synthesized by tests.

CREATE TABLE threads (seq INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL UNIQUE, payload TEXT NOT NULL);

CREATE TRIGGER threads_no_update BEFORE UPDATE ON threads BEGIN SELECT RAISE(ABORT, 'append only'); END;

CREATE TRIGGER threads_no_delete BEFORE DELETE ON threads BEGIN SELECT RAISE(ABORT, 'append only'); END;

CREATE TRIGGER threads_no_replace BEFORE INSERT ON threads WHEN EXISTS (SELECT 1 FROM threads WHERE thread_id=NEW.thread_id OR seq=NEW.seq) BEGIN SELECT RAISE(ABORT, 'duplicate'); END;

CREATE TABLE fabric_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

PRAGMA user_version = 2;
