-- Live schema of state/wiki-compiler.sqlite3 (user_version 0); rows are synthesized by tests.

CREATE TABLE bookmark (seq INTEGER NOT NULL);

CREATE TABLE edits (rev TEXT PRIMARY KEY, drafts TEXT NOT NULL);

CREATE TABLE edit_failures (rev TEXT PRIMARY KEY, attempts INTEGER NOT NULL);

CREATE TABLE edit_entries (rev TEXT PRIMARY KEY, entries TEXT NOT NULL);

CREATE TABLE edit_proposals (rev TEXT PRIMARY KEY, payload TEXT NOT NULL);

CREATE TABLE edit_hunks (rev TEXT NOT NULL, hunk INTEGER NOT NULL, path TEXT NOT NULL, classification TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(rev, hunk));

CREATE TABLE compiled_pages (path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, hash TEXT NOT NULL);

CREATE TABLE generations (path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, result TEXT NOT NULL);

CREATE TABLE section_failures (path TEXT, section TEXT, attempts INTEGER NOT NULL, PRIMARY KEY(path, section));

CREATE TABLE unclassified (id TEXT PRIMARY KEY, first_seen REAL NOT NULL, payload TEXT NOT NULL);

CREATE TABLE batches (seq INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL, result TEXT NOT NULL, bases TEXT NOT NULL, created_at TEXT NOT NULL);

CREATE TABLE batch_failures (fingerprint TEXT PRIMARY KEY, reason TEXT NOT NULL);

CREATE TABLE wiki_promotions (name TEXT PRIMARY KEY, payload TEXT NOT NULL, rejected INTEGER NOT NULL DEFAULT 0);

CREATE TABLE wiki_project_corrections (thread_id TEXT PRIMARY KEY, name TEXT NOT NULL, payload TEXT NOT NULL);

CREATE TABLE wiki_project_activity (name TEXT PRIMARY KEY, archive_seq INTEGER NOT NULL);

CREATE TABLE wiki_evidence_tags (id TEXT, tag TEXT, PRIMARY KEY (id, tag));

CREATE INDEX wiki_evidence_tag ON wiki_evidence_tags(tag);

CREATE VIRTUAL TABLE wiki_evidence_fts USING fts5(id UNINDEXED, content)
/* wiki_evidence_fts(id,content) */;

CREATE TABLE IF NOT EXISTS 'wiki_evidence_fts_data'(id INTEGER PRIMARY KEY, block BLOB);

CREATE TABLE IF NOT EXISTS 'wiki_evidence_fts_idx'(segid, term, pgno, PRIMARY KEY(segid, term)) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS 'wiki_evidence_fts_content'(id INTEGER PRIMARY KEY, c0, c1);

CREATE TABLE IF NOT EXISTS 'wiki_evidence_fts_docsize'(id INTEGER PRIMARY KEY, sz BLOB);

CREATE TABLE IF NOT EXISTS 'wiki_evidence_fts_config'(k PRIMARY KEY, v) WITHOUT ROWID;

CREATE TABLE wiki_evidence (id TEXT PRIMARY KEY, counterpart TEXT);

PRAGMA user_version = 0;
