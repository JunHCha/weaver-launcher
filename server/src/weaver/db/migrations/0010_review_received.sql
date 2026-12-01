-- ADR-054 stage 3: approving a review is two units of work instead of a
-- prepared side-effect journal. The phone's verdict is recorded at once
-- (stage RECEIVED: the decision is durable and its operation queued); the
-- worker's review.apply job writes the dictionary, the Fabric Threads and the
-- review in one transaction (stage APPLIED). PREPARED rows (a decision whose
-- side effects were half replayed by the old loop) no longer exist: the old
-- server applies them before it is stopped, and `weaver db import-sqlite`
-- refuses a file that still has one. A database that holds one stops here.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM summary_review WHERE stage = 'PREPARED') THEN
        RAISE EXCEPTION 'this database holds a review in the PREPARED stage'
            USING HINT = 'apply it with the previous server version (weaver run)'
                ' before migrating';
    END IF;
END
$$;

ALTER TABLE summary_review DROP CONSTRAINT summary_review_stage_check;
ALTER TABLE summary_review
    ADD CONSTRAINT summary_review_stage_check
    CHECK (stage IN ('RECEIVED', 'APPLIED'));
