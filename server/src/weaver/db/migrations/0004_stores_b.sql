-- Stage 2, bundle B: the capture pipeline ledgers ported from per-file SQLite
-- (ADR-054). runtime.sqlite3 -> runtime_*; pipeline.sqlite3 -> pipeline_item,
-- pipeline_revision_floor; spinner.sqlite3 -> spinner_*;
-- webex-provenance.sqlite3 -> webex_provenance; archive_root/index.sqlite3 ->
-- archive_source, archive_capture. Archive payload bodies stay files.

-- Runtime ledger (weaver.runtime.ledger): which archived Sources the loop
-- finished, waits on or retries. Rebuilt, not imported (ADR-054); stage 3 may
-- fold it into pipeline_stage_run. next_attempt_at stays epoch seconds because
-- callers compare it with time.time().
CREATE TABLE runtime_source (
    source_id text PRIMARY KEY,
    status text NOT NULL
        CHECK (status IN ('done', 'waiting_llm', 'failed', 'retry')),
    error_class text,
    attempts integer NOT NULL DEFAULT 0,
    contract_failures integer NOT NULL DEFAULT 0,
    timeout_failures integer NOT NULL DEFAULT 0,
    next_attempt_at double precision,
    updated_at timestamptz NOT NULL
);
CREATE TABLE runtime_batch_fallback (
    source_id text PRIMARY KEY
);
-- day is the caller's local calendar day (YYYY-MM-DD), kept as given.
CREATE TABLE runtime_batch_day (
    day text PRIMARY KEY,
    consecutive_failures integer NOT NULL
);

-- Pipeline observations (weaver.runtime.progress). payload is a serialized
-- PipelineItem. version changes on every write (writers hold the pipeline
-- store lock), so readers can cache parsed items by (count, max(version)).
-- Rebuilt, not imported; stage 3 may replace it with pipeline_stage_run.
CREATE SEQUENCE pipeline_item_version;
CREATE TABLE pipeline_item (
    source_id text PRIMARY KEY,
    payload text NOT NULL,
    version bigint NOT NULL DEFAULT nextval('pipeline_item_version')
);
-- Highest revision of each item that `sources reprocess` discarded.
CREATE TABLE pipeline_revision_floor (
    source_id text PRIMARY KEY,
    revision integer NOT NULL
);

-- Spinner checkpoints (weaver.spinner.pipeline). source/parsed/thread are
-- serialized Source and Script documents.
CREATE TABLE spinner_result (
    source_id text NOT NULL,
    version text NOT NULL,
    source text NOT NULL,
    parsed text,
    thread text,
    PRIMARY KEY (source_id, version)
);
CREATE TABLE spinner_attempt (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id text NOT NULL,
    version text NOT NULL,
    attempt integer NOT NULL,
    stage text NOT NULL,
    status text NOT NULL,
    error_class text,
    elapsed_seconds double precision
);
CREATE INDEX spinner_attempt_source ON spinner_attempt (source_id, version);
-- Recovery marks attempts left running by a dead owner (SpinnerResults.recover).
CREATE INDEX spinner_attempt_running ON spinner_attempt (id)
    WHERE status = 'running';

-- Private Webex lookup (weaver.spinner.webex). body is a serialized
-- WebexProvenance; space_id/day repeat its fields for the Space-day query.
CREATE TABLE webex_provenance (
    source_id text PRIMARY KEY,
    space_id text NOT NULL,
    day text,
    body text NOT NULL
);
CREATE INDEX webex_provenance_space_day ON webex_provenance (space_id, day);

-- Archive index (weaver.archive.store); bodies stay content-addressed files
-- under archive_root/payloads (ADR-024). receipt_json is served byte for byte.
-- channel repeats source_json's channel for the Webex presence check; NULL
-- (an unreadable imported row) counts as possibly Webex.
CREATE TABLE archive_source (
    row_id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    source_id text PRIMARY KEY,
    sha256 text NOT NULL UNIQUE,
    payload_ref text NOT NULL,
    channel text,
    source_json text NOT NULL
);
CREATE TABLE archive_capture (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    capture_id text NOT NULL UNIQUE,
    source_id text NOT NULL REFERENCES archive_source (source_id),
    sha256 text NOT NULL,
    manifest_json text NOT NULL,
    receipt_json text NOT NULL,
    capture_host text
);
CREATE INDEX archive_capture_source ON archive_capture (source_id, seq);
-- The Webex presence check (ArchiveIndex.has_webex_source) on every LLM policy
-- evaluation; its WHERE matches this predicate.
CREATE INDEX archive_source_maybe_webex ON archive_source (row_id)
    WHERE channel = 'webex' OR channel IS NULL;
