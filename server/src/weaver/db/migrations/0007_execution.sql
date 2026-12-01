-- Execution skeleton for the worker and scheduler (ADR-054 stage 3).

-- Why a job is held. Only 'gate' holds are released when the LLM gate
-- reopens; a 'policy' hold (the LLM policy refused the input) or a 'manual'
-- hold stays until it is resumed explicitly. 'exhaust' parks a job that used
-- its last attempt while its on_exhausted callback is retried (see below); it
-- occupies no lane.
ALTER TABLE job ADD COLUMN hold_reason text
    CHECK (hold_reason IN ('gate', 'policy', 'manual', 'exhaust'));
-- Jobs held before this migration have no recorded reason, so none of them is
-- resumed automatically: they become 'manual' holds that a person releases.
UPDATE job SET hold_reason = 'manual' WHERE state = 'held';
ALTER TABLE job ADD CONSTRAINT job_hold_reason_when_held
    CHECK ((state = 'held') = (hold_reason IS NOT NULL));
CREATE INDEX job_held ON job (hold_reason, lane, run_after) WHERE state = 'held';

-- Consecutive Defer()s since the job last failed (capped by the worker).
ALTER TABLE job ADD COLUMN defers integer NOT NULL DEFAULT 0 CHECK (defers >= 0);
-- Failed runs of the job's on_exhausted callback; after the worker's limit the
-- job fails without it and exhaustion_unhandled marks it for repair.
ALTER TABLE job ADD COLUMN exhaust_failures integer NOT NULL DEFAULT 0
    CHECK (exhaust_failures >= 0);
ALTER TABLE job ADD COLUMN exhaustion_unhandled boolean NOT NULL DEFAULT false;
CREATE INDEX job_exhaustion_unhandled ON job (kind) WHERE exhaustion_unhandled;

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
