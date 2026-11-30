-- Live schema of state/wiki-documents.sqlite3 (user_version 0); rows are synthesized by tests.

CREATE TABLE bookmark (seq INTEGER NOT NULL);

CREATE TABLE edits (rev TEXT PRIMARY KEY, drafts TEXT NOT NULL);

CREATE TABLE edit_failures (rev TEXT PRIMARY KEY, attempts INTEGER NOT NULL);

CREATE TABLE edit_entries (rev TEXT PRIMARY KEY, entries TEXT NOT NULL);

CREATE TABLE edit_proposals (rev TEXT PRIMARY KEY, payload TEXT NOT NULL);

CREATE TABLE edit_hunks (rev TEXT NOT NULL, hunk INTEGER NOT NULL, path TEXT NOT NULL, classification TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(rev, hunk));

CREATE TABLE compiled_pages (path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, hash TEXT NOT NULL);

CREATE TABLE generations (path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, result TEXT NOT NULL);

CREATE TABLE documents (key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, title TEXT NOT NULL, bullets TEXT NOT NULL, cautions TEXT NOT NULL);

CREATE TABLE dirty (key TEXT PRIMARY KEY);

CREATE TABLE doc_failures (fingerprint TEXT PRIMARY KEY, attempts INTEGER NOT NULL);

CREATE TABLE kept_old (path TEXT PRIMARY KEY);

PRAGMA user_version = 0;
