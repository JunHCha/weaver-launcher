-- Stage 2, bundle D: the approval chain ported from per-file SQLite
-- (ADR-054). fabric.sqlite3 -> fabric_*; context.sqlite3 -> context_*;
-- proposals.sqlite3 -> proposal_location; summary.sqlite3 -> summary_*;
-- reextract.sqlite3 -> reextract_* (rebuilt, not imported). Summary archives,
-- review projection files and summary.lock stay files.

-- Fabric Thread log (weaver.fabric.store.FabricStore). seq is the log order
-- consumers bookmark (ADR-033): it is issued as max(seq) + 1 while the
-- 'fabric' store lock is held until commit, so it has no gaps and a lower seq
-- is never committed after a higher one. payload is the canonical ThreadDraft
-- JSON, compared byte for byte on retries.
CREATE TABLE fabric_thread (
    seq bigint PRIMARY KEY CHECK (seq > 0),
    thread_id text NOT NULL UNIQUE,
    payload text NOT NULL
);
CREATE FUNCTION fabric_thread_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'fabric_thread is append only';
END;
$$;
CREATE TRIGGER fabric_thread_append_only
    BEFORE UPDATE OR DELETE ON fabric_thread
    FOR EACH ROW EXECUTE FUNCTION fabric_thread_append_only();
CREATE TRIGGER fabric_thread_no_truncate
    BEFORE TRUNCATE ON fabric_thread
    FOR EACH STATEMENT EXECUTE FUNCTION fabric_thread_append_only();
-- 'epoch': the log generation the phone checks with its seq bookmark, written
-- with the first Thread (the import copies the old value).
CREATE TABLE fabric_meta (
    key text PRIMARY KEY,
    value text NOT NULL
);
-- Tag corrections made by the web tag editor (the only ones it may undo).
CREATE TABLE fabric_web_tag_correction (
    thread_id text PRIMARY KEY
);

-- Tag dictionary (weaver.context.ContextDictionary). Names are stored as
-- written; lookups fold them in Python. Rows read in SQLite rowid order keep
-- that order in row_id.
CREATE TABLE context_wiki_page (
    name text PRIMARY KEY,
    kind text NOT NULL,
    summary text NOT NULL
);
CREATE TABLE context_wiki_alias (
    name text NOT NULL,
    alias text NOT NULL,
    PRIMARY KEY (name, alias)
);
CREATE TABLE context_learned_entry (
    row_id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    name text PRIMARY KEY,
    kind text NOT NULL
);
-- Transcript misrecognition -> canonical name.
CREATE TABLE context_correction (
    observed text PRIMARY KEY,
    name text NOT NULL
);
CREATE TABLE context_tree_node (
    name text PRIMARY KEY,
    kind text NOT NULL,
    sphere text NOT NULL
);
-- Keyed by the folded name; payload is a serialized edit (weaver.context._Edit).
CREATE TABLE context_edit (
    name text PRIMARY KEY,
    payload text NOT NULL
);
CREATE TABLE context_project_lifecycle (
    name text PRIMARY KEY,
    promoted boolean NOT NULL,
    archived boolean NOT NULL,
    reverted boolean NOT NULL DEFAULT false
);
-- LLM policy lineage per folded entry name (ADR-046). source_ids is a JSON
-- list. unknown_webex: NULL = no unknown write, true = an unknown write while
-- a Webex Source existed (or might have), false = proven non-Webex.
CREATE TABLE context_entry_origin (
    name text PRIMARY KEY,
    source_ids text NOT NULL,
    unknown_webex boolean
);
CREATE TABLE context_dismissed_pair (
    a text NOT NULL,
    b text NOT NULL,
    PRIMARY KEY (a, b)
);
-- Bumped by every dictionary write, so readers can cache a snapshot by it.
CREATE TABLE context_revision (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    revision bigint NOT NULL
);
INSERT INTO context_revision (revision) VALUES (0);

-- Location proposals (weaver.context.proposals). payload is a serialized
-- LocationProposal; status and updated_at repeat its fields for listing.
CREATE TABLE proposal_location (
    fingerprint text PRIMARY KEY,
    proposal_id text NOT NULL UNIQUE,
    status text NOT NULL CHECK (status IN ('pending', 'accepted', 'rejected')),
    updated_at timestamptz NOT NULL,
    payload text NOT NULL
);

-- Review journal (weaver.loom.summary_state.SummaryState). package, verdict
-- and prepared are serialized documents read back whole. occurred_at keeps
-- the Source time exactly as given (with its offset).
CREATE TABLE summary_package (
    row_id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    id text NOT NULL,
    revision integer NOT NULL,
    package text NOT NULL,
    script text NOT NULL,
    PRIMARY KEY (id, revision)
);
CREATE TABLE summary_source_time (
    id text PRIMARY KEY,
    occurred_at text NOT NULL,
    is_fallback boolean NOT NULL
);
CREATE TABLE summary_contact (
    id text PRIMARY KEY,
    name text NOT NULL
);
-- stage PREPARED: the decision and its side-effect payload are durable;
-- APPLIED: every side effect was written (recovery replays PREPARED rows).
CREATE TABLE summary_review (
    row_id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    id text NOT NULL,
    revision integer NOT NULL,
    verdict text NOT NULL,
    prepared text NOT NULL,
    stage text NOT NULL CHECK (stage IN ('PREPARED', 'APPLIED')),
    PRIMARY KEY (id, revision)
);
-- Review-state only ("대체됨"): never deletes a Source, package or Thread.
CREATE TABLE summary_superseded_source (
    row_id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    source_id text PRIMARY KEY,
    by_source_id text NOT NULL
);
-- Finished packages whose review-file projection is still to be written.
CREATE TABLE summary_pending_projection (
    id text NOT NULL,
    revision integer NOT NULL,
    package text NOT NULL,
    PRIMARY KEY (id, revision)
);

-- Re-extraction journal (weaver.loom.reextract). Rebuilt, not imported:
-- plans are re-made from the current state (ADR-054).
CREATE TABLE reextract_plan (
    key text PRIMARY KEY,
    payload text NOT NULL,
    done boolean NOT NULL
);
CREATE TABLE reextract_run (
    id text PRIMARY KEY,
    checkpoint text NOT NULL
);
