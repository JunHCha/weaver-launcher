-- Live schema of state/context.sqlite3 (user_version 2); rows are synthesized by tests.

CREATE TABLE wiki (name TEXT PRIMARY KEY, kind TEXT NOT NULL, summary TEXT NOT NULL);

CREATE TABLE wiki_alias (name TEXT NOT NULL, alias TEXT NOT NULL, PRIMARY KEY(name, alias));

CREATE TABLE learned (name TEXT PRIMARY KEY, kind TEXT NOT NULL);

CREATE TABLE corrections (observed TEXT PRIMARY KEY, name TEXT NOT NULL);

CREATE TABLE edited (name TEXT PRIMARY KEY, payload TEXT NOT NULL);

CREATE TABLE hidden (name TEXT PRIMARY KEY);

CREATE TABLE project_lifecycle (name TEXT PRIMARY KEY, promoted INTEGER NOT NULL, archived INTEGER NOT NULL, reverted INTEGER NOT NULL DEFAULT 0);

CREATE TABLE tree_nodes (name TEXT PRIMARY KEY, kind TEXT NOT NULL, sphere TEXT NOT NULL);

CREATE TABLE origin_config (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE entry_origins (name TEXT PRIMARY KEY, source_ids TEXT NOT NULL, unknown_at TEXT, unknown_webex INTEGER);

PRAGMA user_version = 2;
