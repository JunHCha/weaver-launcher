-- ADR-054 stage 3, PR-7: where a Source stands is read from pipeline_stage_run
-- and its jobs (weaver.tracking.sources). The newest interpret/summarize row
-- decides: summarize/done is final, failed is final while no source.* job is
-- unfinished. The old per-Source ledger runtime_source goes; the summary
-- batch's runtime_batch_fallback and runtime_batch_day stay.
--
-- A database that already has runtime_source rows (development, rehearsals,
-- and the rows written beside the stages since the job chain) keeps its final
-- Sources final: each done/failed row becomes a summarize attempt with that
-- state, unless the newest interpret/summarize row already says the same. A
-- switch-over starts from an empty database (`weaver db migrate`, then
-- `weaver db import-sqlite`), where the import writes these rows itself.
INSERT INTO pipeline_stage_run (
    source_id, stage, attempt, state, started_at, finished_at, updated_at,
    error_code, job_id
)
SELECT
    r.source_id,
    'summarize',
    COALESCE(
        (SELECT max(p.attempt) FROM pipeline_stage_run p
         WHERE p.source_id = r.source_id AND p.stage = 'summarize'),
        0
    ) + 1,
    r.status,
    NULL,
    r.updated_at,
    r.updated_at,
    CASE WHEN r.status = 'failed' THEN COALESCE(r.error_class, 'failed') END,
    NULL
FROM runtime_source r
WHERE r.status IN ('done', 'failed')
  AND NOT EXISTS (
      SELECT 1 FROM pipeline_stage_run p
      WHERE p.source_id = r.source_id
        AND p.stage IN ('interpret', 'summarize')
        AND p.id = (
            SELECT max(q.id) FROM pipeline_stage_run q
            WHERE q.source_id = r.source_id
              AND q.stage IN ('interpret', 'summarize')
        )
        AND p.state = r.status
  )
ORDER BY r.source_id;

DROP TABLE runtime_source;

-- The newest row of a Source is looked up on every reconcile and status read.
CREATE INDEX pipeline_stage_run_source ON pipeline_stage_run (source_id, id);
