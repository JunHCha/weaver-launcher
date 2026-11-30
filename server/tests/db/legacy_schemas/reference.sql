-- Live schema of state/reference.sqlite3 (user_version 0); rows are synthesized by tests.

CREATE TABLE files(
  sphere TEXT NOT NULL, path TEXT NOT NULL, digest TEXT NOT NULL,
  PRIMARY KEY(sphere, path));

CREATE TABLE chunks(
  id INTEGER PRIMARY KEY, sphere TEXT NOT NULL, path TEXT NOT NULL,
  heading TEXT NOT NULL, ordinal INTEGER NOT NULL, text TEXT NOT NULL,
  tags_json TEXT NOT NULL, folder TEXT NOT NULL, links_json TEXT NOT NULL,
  frontmatter_json TEXT NOT NULL);

CREATE INDEX chunks_path ON chunks(sphere, path);

CREATE VIRTUAL TABLE chunks_fts USING fts5(
  heading, text, tags, folder,
  content='chunks', content_rowid='id', tokenize='trigram')
/* chunks_fts(heading,text,tags,folder) */;

CREATE TABLE IF NOT EXISTS 'chunks_fts_data'(id INTEGER PRIMARY KEY, block BLOB);

CREATE TABLE IF NOT EXISTS 'chunks_fts_idx'(segid, term, pgno, PRIMARY KEY(segid, term)) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS 'chunks_fts_docsize'(id INTEGER PRIMARY KEY, sz BLOB);

CREATE TABLE IF NOT EXISTS 'chunks_fts_config'(k PRIMARY KEY, v) WITHOUT ROWID;

CREATE TABLE vault_state(
  sphere TEXT PRIMARY KEY, last_commit TEXT, indexed_at TEXT NOT NULL);

PRAGMA user_version = 0;
