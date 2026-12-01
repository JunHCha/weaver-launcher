-- Stage 2, bundle C: Wiki state and the reference index ported from per-file
-- SQLite (ADR-054). wiki.sqlite3 -> wiki_page*, wiki_*_edit, wiki_binding;
-- wiki-compiler.sqlite3 and wiki-documents.sqlite3 -> wiki_compiler_*,
-- wiki_document_*, wiki_generation; wiki-digest.sqlite3 -> wiki_digest_*;
-- wiki-feedback.sqlite3 -> wiki_feedback_*; wiki-checkbox.sqlite3 ->
-- wiki_checkbox_*; wiki-queries.sqlite3 -> wiki_query_bookmark;
-- reference.sqlite3 -> reference_*. wiki.git and vault files stay files.
--
-- wiki-compiler.sqlite3 and wiki-documents.sqlite3 held the same Compiler
-- tables for two compilers; ``scope`` names the former file (and the store
-- lock), as it does for the generation cache that wiki-digest.sqlite3 shared.

-- Protected pages (weaver.wiki.store.WikiPages). content is the committed
-- file baseline, byte for byte. since and mtime are epoch seconds compared
-- with file mtimes. version changes on every insert or update so the phone
-- feed can cache page hints by (count, max(version)).
CREATE SEQUENCE wiki_page_version;
CREATE TABLE wiki_page (
    path text PRIMARY KEY,
    content bytea NOT NULL,
    rev text NOT NULL,
    readonly boolean NOT NULL,
    candidate text,
    since double precision,
    mtime double precision,
    version bigint NOT NULL DEFAULT nextval('wiki_page_version')
);
CREATE TABLE wiki_page_id (
    path text PRIMARY KEY,
    id text NOT NULL UNIQUE
);
-- payload is a serialized HumanEdit; row_id keeps SQLite's delivery order.
CREATE TABLE wiki_pending_edit (
    row_id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    rev text PRIMARY KEY,
    payload text NOT NULL
);
CREATE TABLE wiki_human_edit (
    row_id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    rev text PRIMARY KEY,
    payload text NOT NULL
);
-- The vault and folder this state serves (one row).
CREATE TABLE wiki_binding (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    vault text NOT NULL,
    folder text NOT NULL
);

-- Compiler state shared by the section compiler ('wiki-compiler') and the
-- PARA document compiler ('wiki-documents'). JSON columns are documents read
-- back whole, never queried.
CREATE TABLE wiki_compiler_bookmark (
    scope text PRIMARY KEY CHECK (scope IN ('wiki-compiler', 'wiki-documents')),
    seq bigint NOT NULL
);
CREATE TABLE wiki_compiler_edit (
    scope text NOT NULL CHECK (scope IN ('wiki-compiler', 'wiki-documents')),
    rev text NOT NULL,
    drafts text NOT NULL,
    PRIMARY KEY (scope, rev)
);
CREATE TABLE wiki_compiler_edit_failure (
    scope text NOT NULL CHECK (scope IN ('wiki-compiler', 'wiki-documents')),
    rev text NOT NULL,
    attempts integer NOT NULL,
    PRIMARY KEY (scope, rev)
);
CREATE TABLE wiki_compiler_edit_entry (
    scope text NOT NULL CHECK (scope IN ('wiki-compiler', 'wiki-documents')),
    rev text NOT NULL,
    entries text NOT NULL,
    PRIMARY KEY (scope, rev)
);
CREATE TABLE wiki_compiler_edit_proposal (
    scope text NOT NULL CHECK (scope IN ('wiki-compiler', 'wiki-documents')),
    rev text NOT NULL,
    payload text NOT NULL,
    PRIMARY KEY (scope, rev)
);
CREATE TABLE wiki_compiler_edit_hunk (
    scope text NOT NULL CHECK (scope IN ('wiki-compiler', 'wiki-documents')),
    rev text NOT NULL,
    hunk integer NOT NULL,
    path text NOT NULL,
    classification text NOT NULL,
    payload text NOT NULL,
    PRIMARY KEY (scope, rev, hunk)
);
-- compiled_pages: the page hash written for an input fingerprint.
CREATE TABLE wiki_compiler_page (
    scope text NOT NULL CHECK (scope IN ('wiki-compiler', 'wiki-documents')),
    path text NOT NULL,
    fingerprint text NOT NULL,
    hash text NOT NULL,
    PRIMARY KEY (scope, path)
);
-- Durable per-page generation cache (weaver.wiki.generation).
CREATE TABLE wiki_generation (
    scope text NOT NULL
        CHECK (scope IN ('wiki-compiler', 'wiki-documents', 'wiki-digest')),
    path text NOT NULL,
    fingerprint text NOT NULL,
    result text NOT NULL,
    PRIMARY KEY (scope, path)
);

-- Section compiler only (weaver.wiki.batch). first_seen is epoch seconds.
CREATE TABLE wiki_compiler_section_failure (
    path text NOT NULL,
    section text NOT NULL,
    attempts integer NOT NULL,
    PRIMARY KEY (path, section)
);
CREATE TABLE wiki_compiler_unclassified (
    row_id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    id text PRIMARY KEY,
    first_seen double precision NOT NULL,
    payload text NOT NULL
);
CREATE TABLE wiki_compiler_batch (
    seq bigint PRIMARY KEY,
    fingerprint text NOT NULL,
    result text NOT NULL,
    bases text NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE TABLE wiki_compiler_batch_failure (
    fingerprint text PRIMARY KEY,
    reason text NOT NULL
);

-- Project promotion history (weaver.wiki.promotion); lives with the section
-- compiler's state for both compilers. row_id keeps SQLite's replay order.
CREATE TABLE wiki_compiler_promotion (
    row_id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    name text PRIMARY KEY,
    payload text NOT NULL,
    rejected boolean NOT NULL DEFAULT false
);
CREATE TABLE wiki_compiler_project_correction (
    row_id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    thread_id text PRIMARY KEY,
    name text NOT NULL,
    payload text NOT NULL
);
CREATE TABLE wiki_compiler_project_activity (
    name text PRIMARY KEY,
    archive_seq bigint NOT NULL
);

-- PARA document compiler only (weaver.wiki.documents).
CREATE TABLE wiki_document (
    key text PRIMARY KEY,
    fingerprint text NOT NULL,
    title text NOT NULL,
    bullets text NOT NULL,
    cautions text NOT NULL
);
CREATE TABLE wiki_document_dirty (
    key text PRIMARY KEY
);
CREATE TABLE wiki_document_failure (
    fingerprint text PRIMARY KEY,
    attempts integer NOT NULL
);
CREATE TABLE wiki_document_kept_old (
    path text PRIMARY KEY
);

-- Calendar digests (weaver.wiki.digest). day is the local YYYY-MM-DD.
CREATE TABLE wiki_digest_page (
    path text PRIMARY KEY,
    fingerprint text NOT NULL
);
CREATE TABLE wiki_digest_bookmark (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    seq bigint NOT NULL
);
CREATE TABLE wiki_digest_summary (
    path text PRIMARY KEY,
    text text NOT NULL
);
CREATE TABLE wiki_digest_card (
    day text NOT NULL,
    key text NOT NULL,
    headline text NOT NULL,
    bullets text NOT NULL,
    thread_ids text NOT NULL,
    PRIMARY KEY (day, key)
);

-- Document feedback (weaver.wiki.feedback). seq replaces AUTOINCREMENT.
CREATE TABLE wiki_feedback_item (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    feedback_id text NOT NULL UNIQUE,
    client_key text NOT NULL UNIQUE,
    document_id text NOT NULL,
    page_key text NOT NULL,
    bullet_id text,
    text text NOT NULL,
    chips text NOT NULL,
    status text NOT NULL,
    classification text,
    result text,
    thread_ids text NOT NULL,
    directive text,
    directive_active boolean NOT NULL DEFAULT false,
    plan text,
    attempts integer NOT NULL DEFAULT 0,
    retract_pending boolean NOT NULL DEFAULT false,
    undone_at timestamptz,
    undone_key text,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);
CREATE INDEX wiki_feedback_item_document ON wiki_feedback_item (document_id, seq);
CREATE TABLE wiki_feedback_changed (
    page_key text PRIMARY KEY
);

-- Checkbox completion (weaver.wiki.checkbox).
CREATE TABLE wiki_checkbox_discard_alert (
    path text NOT NULL,
    digest text NOT NULL,
    PRIMARY KEY (path, digest)
);
CREATE TABLE wiki_checkbox_rendered_done (
    block text PRIMARY KEY
);

-- Query pages (weaver.runtime.wiki). Rebuilt, not imported (ADR-054).
CREATE TABLE wiki_query_bookmark (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    seq bigint NOT NULL
);

-- Reference index (weaver.reference.index). search is the case-folded
-- heading, text, tags and folder joined by newlines (a search token never
-- spans one), matched with LIKE; token_count is the number of trigrams in
-- those four columns, the document length of SQLite FTS5's bm25 ranking.
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE TABLE reference_file (
    sphere text NOT NULL,
    path text NOT NULL,
    digest text NOT NULL,
    PRIMARY KEY (sphere, path)
);
CREATE TABLE reference_chunk (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sphere text NOT NULL,
    path text NOT NULL,
    heading text NOT NULL,
    ordinal integer NOT NULL,
    text text NOT NULL,
    tags jsonb NOT NULL,
    folder text NOT NULL,
    links jsonb NOT NULL,
    frontmatter text NOT NULL,
    search text NOT NULL,
    token_count integer NOT NULL
);
CREATE INDEX reference_chunk_path ON reference_chunk (sphere, path);
CREATE INDEX reference_chunk_search ON reference_chunk
    USING gin (search gin_trgm_ops);
-- bm25 corpus totals (chunk count, trigram total), rewritten by every sync
-- transaction that changes reference_chunk.
CREATE TABLE reference_stats (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    chunks bigint NOT NULL,
    tokens bigint NOT NULL
);
CREATE TABLE reference_vault_state (
    sphere text PRIMARY KEY,
    last_commit text,
    indexed_at timestamptz NOT NULL
);
