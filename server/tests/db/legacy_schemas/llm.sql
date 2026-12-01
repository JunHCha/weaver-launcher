-- Live schema of state/llm.sqlite3 (user_version 0); rows are synthesized by tests.

CREATE TABLE llm_calls (
                id TEXT PRIMARY KEY, month TEXT NOT NULL,
                charged_nano INTEGER NOT NULL, record TEXT NOT NULL
            );

CREATE TABLE cli_daily (day TEXT PRIMARY KEY, calls INTEGER NOT NULL);

CREATE INDEX llm_month ON llm_calls(month);

CREATE TABLE cli_timeouts (day TEXT PRIMARY KEY, calls INTEGER NOT NULL);

CREATE TABLE cli_wiki_pauses (day TEXT PRIMARY KEY);

CREATE TABLE llm_policy_backlog (source_id TEXT PRIMARY KEY, blocked_at TEXT NOT NULL);

PRAGMA user_version = 0;
