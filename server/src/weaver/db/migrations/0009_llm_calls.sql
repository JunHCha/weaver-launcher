-- ADR-054 stage 3: one table for every LLM call (weaver.llm.ledger).
-- The stage-2 copies of the old ledger (llm_ledger_call and its day counters)
-- are replaced by llm_call rows; the limits are computed from those rows:
--   month         UTC 'YYYY-MM' whose budget the call's charge counts in
--   charged_nano  held reservation while pending, then the call's charge
--   cli_day       caller's local day whose subscription CLI slot the call took
--                 (NULL: it took none); the daily cap counts these rows except
--                 rate_limited/usage_limited, the day's timeouts its 'timeout'
--                 rows. Wiki's timeout pause is derived from the latter.
--   detail        the rest of the redacted call record (usage, attempts, ...)
-- outcome is 'pending' until the call finishes, 'abandoned' when a process
-- died during it, otherwise 'succeeded' or the stable error code.
-- llm_policy_backlog stays. Rows of the dropped tables are not moved: the
-- integration database holds no real data, and `weaver db import-sqlite`
-- imports the old llm.sqlite3 straight into llm_call. A database that already
-- holds old-format rows (imported by the stage-2 command) is refused instead
-- of losing its month totals and day counts; the whole migration rolls back.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM llm_ledger_call)
        OR EXISTS (SELECT 1 FROM llm_ledger_cli_daily)
        OR EXISTS (SELECT 1 FROM llm_ledger_cli_timeout)
        OR EXISTS (SELECT 1 FROM llm_ledger_wiki_pause)
    THEN
        RAISE EXCEPTION 'this database holds the LLM ledger in its previous format'
            USING HINT = 'create a new database, run `weaver db migrate`, then run'
                ' `weaver db import-sqlite` again';
    END IF;
END
$$;

ALTER TABLE llm_call
    ADD COLUMN month text,
    ADD COLUMN charged_nano bigint NOT NULL DEFAULT 0,
    ADD COLUMN cli_day text,
    ADD COLUMN finished_at timestamptz,
    ADD COLUMN detail jsonb NOT NULL DEFAULT '{}'::jsonb;
UPDATE llm_call SET month = to_char(started_at AT TIME ZONE 'UTC', 'YYYY-MM'),
    finished_at = started_at;
ALTER TABLE llm_call ALTER COLUMN month SET NOT NULL;

CREATE INDEX llm_call_month ON llm_call (month);
CREATE INDEX llm_call_cli_day ON llm_call (cli_day) WHERE cli_day IS NOT NULL;
-- pending rows at startup, the last success and rate limits after it
CREATE INDEX llm_call_outcome ON llm_call (outcome, id);

DROP TABLE llm_ledger_call;
DROP TABLE llm_ledger_cli_daily;
DROP TABLE llm_ledger_cli_timeout;
DROP TABLE llm_ledger_wiki_pause;
