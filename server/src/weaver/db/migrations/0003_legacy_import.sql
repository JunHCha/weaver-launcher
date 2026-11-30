-- One row per area whose per-file SQLite state has been imported into
-- PostgreSQL. Servers refuse to start while an area's old file exists without
-- its row (weaver.db.legacy), so unimported state is never silently ignored.
CREATE TABLE legacy_import (
    area text PRIMARY KEY,
    imported_at timestamptz NOT NULL
);
