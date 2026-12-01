-- Live schema of state/wiki-feedback.sqlite3 (user_version 0); rows are synthesized by tests.

CREATE TABLE feedback (seq INTEGER PRIMARY KEY AUTOINCREMENT, feedback_id TEXT NOT NULL UNIQUE, client_key TEXT NOT NULL UNIQUE, document_id TEXT NOT NULL, page_key TEXT NOT NULL, bullet_id TEXT, text TEXT NOT NULL, chips TEXT NOT NULL, status TEXT NOT NULL, classification TEXT, result TEXT, thread_ids TEXT NOT NULL, directive TEXT, directive_active INTEGER NOT NULL DEFAULT 0, plan TEXT, attempts INTEGER NOT NULL DEFAULT 0, retract_pending INTEGER NOT NULL DEFAULT 0, undone_at TEXT, undone_key TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);

CREATE TABLE changed (page_key TEXT PRIMARY KEY);

PRAGMA user_version = 0;
