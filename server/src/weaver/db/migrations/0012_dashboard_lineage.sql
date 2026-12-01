-- ADR-054 stage 4: what the pipeline dashboard (weaver.tracking.dashboard)
-- reads to trace a Thread back to its review and LLM calls, and the indexes
-- its lists and lineage use. Columns only are added; rows written before
-- this migration (and rows `weaver db import-sqlite` carries over) keep NULL
-- there: the dashboard then reports the link or the time as unknown.
--
-- summary_package.llm_call_id: the summary call that drafted revision 1 (a
--   batch call for every member of its batch), written with the package.
-- summary_package.created_at: when the revision was stored.
-- summary_review.apply_job_id / apply_llm_call_id: the review.apply job that
--   applied an approval or edit, and its extraction call, written in the
--   unit that marks the review APPLIED. `jobs.prune` keeps that job.

ALTER TABLE summary_package
    ADD COLUMN llm_call_id bigint REFERENCES llm_call (id) ON DELETE SET NULL,
    ADD COLUMN created_at timestamptz;
ALTER TABLE summary_review
    ADD COLUMN apply_job_id bigint REFERENCES job (id) ON DELETE SET NULL,
    ADD COLUMN apply_llm_call_id bigint REFERENCES llm_call (id) ON DELETE SET NULL;

-- A text column holding a JSON document, read by key for an index. NULL for
-- a document that does not parse (an unreadable imported row), so building
-- or using the index never fails on one.
CREATE FUNCTION weaver_json_field(document text, field text) RETURNS text
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $$
BEGIN
    RETURN document::jsonb ->> field;
EXCEPTION WHEN others THEN
    RETURN NULL;
END;
$$;

-- The Threads a Thread retracts, amends or corrects (its `retracts`,
-- `amends` and `correction.target`), for finding the Threads that name one
-- (a Thread's lineage and effective tags) by exact id through an index
-- instead of scanning every body. Empty for a document that does not parse.
CREATE FUNCTION weaver_thread_refs(document text) RETURNS text[]
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $$
DECLARE
    parsed jsonb;
BEGIN
    parsed := document::jsonb;
    RETURN array_remove(ARRAY[
        parsed ->> 'retracts',
        parsed ->> 'amends',
        parsed -> 'correction' ->> 'target'
    ], NULL);
EXCEPTION WHEN others THEN
    RETURN '{}'::text[];
END;
$$;
CREATE INDEX fabric_thread_refs
    ON fabric_thread USING gin (weaver_thread_refs(payload));

-- A Source's Threads and packages (counts per listed Source, a trace, a
-- lineage) without parsing every row.
CREATE INDEX fabric_thread_source
    ON fabric_thread (weaver_json_field(payload, 'source_id'), seq);
CREATE INDEX summary_package_source
    ON summary_package (weaver_json_field(package, 'source_id'), revision);
-- The newest job of a dedupe key (a verdict's review.apply job).
CREATE INDEX job_dedupe_key ON job (dedupe_key, id) WHERE dedupe_key IS NOT NULL;
-- A job's LLM calls (lineage), and the ON DELETE SET NULL of `jobs.prune`.
CREATE INDEX llm_call_job ON llm_call (job_id) WHERE job_id IS NOT NULL;
CREATE INDEX pipeline_stage_run_job ON pipeline_stage_run (job_id)
    WHERE job_id IS NOT NULL;
-- Prompt statistics and a prompt's recent calls.
CREATE INDEX llm_call_prompt ON llm_call (prompt_id, id) WHERE prompt_id IS NOT NULL;
