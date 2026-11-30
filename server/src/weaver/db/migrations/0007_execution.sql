-- Execution skeleton for the worker and scheduler (ADR-054 stage 3).

-- Why a job is held. Only 'gate' holds are released when the LLM gate
-- reopens; a 'policy' hold (the LLM policy refused the input) or a 'manual'
-- hold stays until it is resumed explicitly.
ALTER TABLE job ADD COLUMN hold_reason text
    CHECK (hold_reason IN ('gate', 'policy', 'manual'));
UPDATE job SET hold_reason = 'manual' WHERE state = 'held';
ALTER TABLE job ADD CONSTRAINT job_hold_reason_when_held
    CHECK ((state = 'held') = (hold_reason IS NOT NULL));
CREATE INDEX job_held ON job (hold_reason, lane) WHERE state = 'held';

-- A schedule runs either every interval_seconds or once a day at daily_at
-- local time in timezone (an IANA name).
ALTER TABLE schedule ALTER COLUMN interval_seconds DROP NOT NULL;
ALTER TABLE schedule ADD COLUMN daily_at time;
ALTER TABLE schedule ADD COLUMN timezone text;
ALTER TABLE schedule ADD CONSTRAINT schedule_one_rule CHECK (
    (interval_seconds IS NULL) <> (daily_at IS NULL)
    AND (daily_at IS NULL) = (timezone IS NULL)
);

-- Highest seq deleted by outbox pruning: a subscriber resuming below it has
-- missed events that no longer exist.
ALTER TABLE outbox_sequence ADD COLUMN pruned_through bigint NOT NULL DEFAULT 0;
