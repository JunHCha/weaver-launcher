-- Foundation for the API/worker/scheduler split (ADR-054): job queue,
-- transactional outbox, scheduler slots and pipeline tracking.
-- Timestamps are written by the application's injected clock; only the seed
-- row of llm_gate uses the migration time.

CREATE TABLE job (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind text NOT NULL,
    lane text NOT NULL,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    source_id text,
    state text NOT NULL
        CHECK (state IN ('queued', 'running', 'succeeded', 'failed', 'held')),
    run_after timestamptz NOT NULL,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts integer NOT NULL CHECK (max_attempts >= 1),
    locked_by text,
    heartbeat_at timestamptz,
    last_error text,
    dedupe_key text,
    created_at timestamptz NOT NULL,
    finished_at timestamptz,
    CHECK ((state = 'running') = (locked_by IS NOT NULL))
);

-- At most one unfinished job per dedupe key; finished jobs do not block a rerun.
CREATE UNIQUE INDEX job_dedupe_unfinished ON job (dedupe_key)
    WHERE dedupe_key IS NOT NULL AND state IN ('queued', 'running', 'held');
CREATE INDEX job_ready ON job (run_after, id) WHERE state = 'queued';
CREATE INDEX job_running ON job (lane, heartbeat_at) WHERE state = 'running';
CREATE INDEX job_source ON job (source_id) WHERE source_id IS NOT NULL;

-- Gapless, commit-ordered event numbers: the counter row stays locked until the
-- writing transaction ends, so a lower seq can never become visible later.
CREATE TABLE outbox_sequence (
    id boolean PRIMARY KEY DEFAULT true CHECK (id),
    last_seq bigint NOT NULL
);
INSERT INTO outbox_sequence (id, last_seq) VALUES (true, 0);

CREATE TABLE outbox_event (
    seq bigint PRIMARY KEY,
    topic text NOT NULL,
    subject_id text,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL
);

CREATE TABLE schedule (
    name text PRIMARY KEY,
    interval_seconds double precision NOT NULL CHECK (interval_seconds > 0),
    next_run_at timestamptz NOT NULL,
    last_enqueued_at timestamptz,
    last_job_id bigint REFERENCES job (id) ON DELETE SET NULL
);

CREATE TABLE pipeline_stage_run (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id text NOT NULL,
    stage text NOT NULL CHECK (
        stage IN (
            'collect', 'interpret', 'summarize', 'review', 'approve', 'fabric', 'wiki'
        )
    ),
    attempt integer NOT NULL CHECK (attempt >= 1),
    state text NOT NULL
        CHECK (state IN ('waiting', 'running', 'done', 'failed', 'held')),
    started_at timestamptz,
    finished_at timestamptz,
    updated_at timestamptz NOT NULL,
    error_code text,
    error_detail text,
    job_id bigint REFERENCES job (id) ON DELETE SET NULL,
    UNIQUE (source_id, stage, attempt)
);
CREATE INDEX pipeline_stage_run_stage ON pipeline_stage_run (stage, state);

CREATE TABLE prompt_version (
    prompt_id text NOT NULL,
    version text NOT NULL,
    path text NOT NULL,
    symbol text NOT NULL,
    inputs jsonb NOT NULL DEFAULT '[]'::jsonb,
    first_seen_at timestamptz NOT NULL,
    PRIMARY KEY (prompt_id, version)
);

CREATE TABLE llm_call (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id bigint REFERENCES job (id) ON DELETE SET NULL,
    source_id text,
    stage text,
    purpose text NOT NULL,
    backend text NOT NULL,
    model text,
    prompt_id text,
    prompt_version text,
    input_tokens integer,
    output_tokens integer,
    duration_ms integer,
    outcome text NOT NULL,
    started_at timestamptz NOT NULL,
    FOREIGN KEY (prompt_id, prompt_version)
        REFERENCES prompt_version (prompt_id, version)
);
CREATE INDEX llm_call_started ON llm_call (started_at);
CREATE INDEX llm_call_source ON llm_call (source_id) WHERE source_id IS NOT NULL;

CREATE TABLE llm_gate (
    id boolean PRIMARY KEY DEFAULT true CHECK (id),
    state text NOT NULL CHECK (state IN ('open', 'closed')),
    reason text,
    resume_at timestamptz,
    updated_at timestamptz NOT NULL
);
INSERT INTO llm_gate (id, state, updated_at) VALUES (true, 'open', now());
