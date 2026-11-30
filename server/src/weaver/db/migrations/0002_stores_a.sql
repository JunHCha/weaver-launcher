-- Stage 2, bundle A: leaf ledgers ported from per-file SQLite (ADR-054).
-- llm.sqlite3 -> llm_ledger_*, llm_policy_backlog; alerts.sqlite3 -> alert_*;
-- mobile.sqlite3 -> mobile_*; action-outbox.sqlite3 -> action_outbox, action_meta.
-- row_id columns replace SQLite rowid where code reads rows in insertion order.

-- LLM accounting (weaver.llm.ledger). Overlaps llm_call/llm_gate from 0001;
-- merging them is stage 3.
CREATE TABLE llm_ledger_call (
    row_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    id text NOT NULL UNIQUE,
    month text NOT NULL,
    charged_nano bigint NOT NULL,
    record jsonb NOT NULL
);
CREATE INDEX llm_ledger_call_month ON llm_ledger_call (month);

-- Days are the caller's local calendar day (YYYY-MM-DD), kept as given.
CREATE TABLE llm_ledger_cli_daily (
    day text PRIMARY KEY,
    calls integer NOT NULL CHECK (calls >= 0)
);
CREATE TABLE llm_ledger_cli_timeout (
    day text PRIMARY KEY,
    calls integer NOT NULL CHECK (calls >= 0)
);
CREATE TABLE llm_ledger_wiki_pause (
    day text PRIMARY KEY
);
CREATE TABLE llm_policy_backlog (
    source_id text PRIMARY KEY,
    blocked_at timestamptz NOT NULL
);

-- Alerts (weaver.alert.history). History rows are never deleted.
CREATE TABLE alert_log (
    row_id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    alert_id text PRIMARY KEY,
    package_id text NOT NULL,
    thread_id text NOT NULL,
    basis text NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE INDEX alert_log_package ON alert_log (package_id, thread_id);

-- body is the exact serialized Alert (compared byte for byte); NULL once expired.
CREATE TABLE alert_delivery (
    alert_id text PRIMARY KEY REFERENCES alert_log (alert_id),
    body text,
    projected boolean NOT NULL DEFAULT false
);
CREATE TABLE alert_ack (
    device_id text NOT NULL,
    alert_id text NOT NULL,
    received_at timestamptz NOT NULL,
    PRIMARY KEY (device_id, alert_id)
);
CREATE INDEX alert_ack_alert ON alert_ack (alert_id);
CREATE TABLE alert_wiki_event (
    event_id text PRIMARY KEY,
    alert_id text NOT NULL REFERENCES alert_log (alert_id) ON DELETE CASCADE
);
CREATE TABLE alert_wiki_seen (
    alert_id text PRIMARY KEY REFERENCES alert_log (alert_id) ON DELETE CASCADE
);

-- Phone API (weaver.mobile.store). operations/staged are the intake journal
-- that stage 3 removes together with MobileApplier.
CREATE TABLE mobile_meta (
    key text PRIMARY KEY,
    value text NOT NULL
);
CREATE TABLE mobile_device (
    row_id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    device_id text PRIMARY KEY,
    label text NOT NULL,
    node_id text NOT NULL,
    login_name text,
    token_hash text NOT NULL UNIQUE,
    scopes text NOT NULL,
    executor boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL,
    revoked_at timestamptz
);
CREATE TABLE mobile_shepherd (
    instance_id text PRIMARY KEY,
    device_id text NOT NULL UNIQUE,
    transport text NOT NULL
);
CREATE TABLE mobile_operation (
    row_id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    operation_id text PRIMARY KEY,
    kind text NOT NULL,
    device_id text NOT NULL,
    key text NOT NULL,
    content_hash text NOT NULL,
    status text NOT NULL,
    error text,
    target_id text NOT NULL,
    target_revision integer,
    payload text,
    result text,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    UNIQUE (kind, key)
);
CREATE INDEX mobile_operation_pending ON mobile_operation (kind, status);

-- seq is the phone's change cursor: never reused, visible in commit order
-- because writers hold the mobile store lock (weaver.db.store).
CREATE TABLE mobile_feed (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind text NOT NULL,
    resource_id text NOT NULL,
    revision integer,
    op text NOT NULL,
    digest text NOT NULL,
    body text,
    UNIQUE (kind, resource_id)
);
CREATE TABLE mobile_checkpoint (
    device_id text PRIMARY KEY,
    epoch text NOT NULL,
    seq bigint NOT NULL,
    updated_at timestamptz NOT NULL
);
CREATE TABLE mobile_transport (
    feature text PRIMARY KEY,
    transport text NOT NULL,
    changed_at timestamptz NOT NULL
);
CREATE TABLE mobile_staged (
    capture_id text PRIMARY KEY,
    device_id text NOT NULL,
    sha256 text NOT NULL,
    size bigint NOT NULL,
    created_at timestamptz NOT NULL
);

-- Calendar Actions (weaver.action.outbox). next_attempt_at stays epoch seconds
-- because callers compare it with time.time().
CREATE TABLE action_outbox (
    row_id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    action_id text PRIMARY KEY,
    idempotency_key text NOT NULL UNIQUE,
    kind text NOT NULL,
    thread_id text NOT NULL,
    seq bigint NOT NULL,
    source_id text NOT NULL,
    input_version integer NOT NULL,
    payload text NOT NULL,
    lineage text NOT NULL,
    position integer NOT NULL,
    status text NOT NULL
        CHECK (status IN ('pending', 'completed', 'failed', 'skipped')),
    attempts integer NOT NULL DEFAULT 0,
    next_attempt_at double precision,
    error text,
    external_id text,
    UNIQUE (lineage, position)
);
CREATE TABLE action_meta (
    key text PRIMARY KEY,
    value bigint NOT NULL
);
