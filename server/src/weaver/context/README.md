# Context dictionary

`ContextDictionary(database, archive=...)` keeps the dictionary in PostgreSQL
(`context_*` tables, migration 0006). Constructing it writes nothing. Every
read-modify-write holds the `context` store lock until it commits, so edits from
the loop, the loopback web UI and the phone API are serialized, and bumps
`context_revision`, which readers use as a snapshot cache key.

Public API for CLI and web callers:

- `snapshot()` reads the dictionary once at one point in time and returns a
  `DictionarySnapshot` for repeated in-memory `resolve(name)` and `candidates`.
  Canonical names take precedence over aliases, compared in NFC with Unicode
  casefold with all Unicode whitespace removed; canonical and alias collisions
  resolve in stable canonical name order (canonical names always win). A new wiki
  page whose canonical name equals an existing alias remains a distinct entry.
- `list_entries(limit=None)` returns stable name-sorted `ContextEntry` values.
  `resolve(name)` returns an entry or `None`; `kind_of(name)` uses that resolution.
  Speech misrecognitions are transcript candidates, not tag aliases.
- `add_entry(name, kind, aliases=(), human_edited=True,
  drop_conflicting_aliases=False)` returns the entry. An already resolved name
  is a no-op, including on retry. Automatic creation uses `human_edited=False`;
  a wiki page with the same name then wins for kind, summary and aliases, just
  as it does over a learned entry. The automatic fallback survives wiki deletion.
  Approval uses `drop_conflicting_aliases=True` to discard only aliases that
  became occupied after preparation; it logs a content-free warning and still
  creates the entry, so Fabric append can proceed. A now-occupied canonical name
  returns the existing entry instead.
- `rename(name, new_name, human_edited=True)` retains the old name as an alias.
  The automatic `human_edited=False` path accepts only unedited learned entries,
  keeps that flag false and stores the former spelling only as a transcript
  correction (never a tag alias). `set_kind(name, kind)`,
  `add_alias(name, alias, human_edited=True)`, `remove_alias(name, alias)` and `merge(source, target)`
  return the updated entry and mark it `human_edited`. Every edit reads and writes
  within one transaction holding the store lock. Merge retains the target kind,
  combined aliases and learned corrections.
- Human edits store only name/kind overrides and added/removed alias sets.
  Summaries and unedited aliases follow the current wiki snapshot; a rename alone
  also follows wiki kind changes. Removing an alias for a renamed/merged source
  reveals its wiki page again. Wiki-origin edits are deleted when all their source
  wiki pages disappear from the snapshot; renamed learned contributions and
  corrections remain as learned entries. Standalone entries remain until an
  explicit future deletion API is provided. No persistent hidden-name tombstone
  can suppress a later wiki page.
- Unknown edit targets, blank labels, unsupported kinds and new conflicting names
  or aliases raise `ValueError` unless automatic conflict filtering was requested.

`sync_from_pages` replaces the wiki snapshot; `learn` retains latest
observed-spelling ownership. Renames/merges do not rewrite historical Fabric
tags, so follow-up tools should resolve those tags through the dictionary.

Automatic alias insertion uses `add_alias(name, alias, human_edited=False)`.
It preserves the existing human-edit flag, follows subsequent wiki kind/summary
changes, and cannot restore an alias a human explicitly removed. Collisions
still raise ValueError. Alias-only automatic payloads use an optional
`automatic_aliases` field in edit rows; payloads without that field remain
readable. Normal add_entry retry semantics are unchanged;
callers must explicitly add aliases to an already existing canonical entry.

Kinds follow PARA: `project` is a curated project, `area` a broad ongoing
responsibility, and `topic` a resource; `person` and `organization` identify
parties. Kind labels are stored without a closed SQL enum. Wiki page roles map
`project → project`, `operation → area`, `reference → topic`, and person and
organization unchanged. `page_role` takes precedence over a legacy `kind` field
when synchronizing pages. Web dictionary edits and `/api/tags` accept `area`.

A Wiki-synced project with `human_edited=False` and `promoted=False` remains resolvable for history
and dictionary management, but is excluded from approval/Wiki extraction tag
candidates, including recent-tag hints. Existing curated projects and existing
learned projects may be tagged when clearly relevant. Automatic approval and
bootstrap never create a project. Wiki batch promotion registers projects with
`human_edited=False` and `promoted=True`, making active projects eligible.
`set_project_lifecycle(name, promoted=None, archived=..., reverted=None)` stores automatic flags
separately from human overrides, without changing their provenance. Flags survive
Wiki sync and follow human renames/merges through historical aliases. Archived
projects remain resolvable but are excluded from all extraction tag hints and
validation. Human-reverted promotions set `promotion_reverted=True` and
`promoted=False`, which excludes even learned or human-edited entries from tag
candidates. See
[`wiki/README.md`](../wiki/README.md) for promotion and suppression journaling.

## tree source

`source="tree"` entries mirror the vault tag and folder tree. They are
read-only: `rename`, `set_kind`, `add_alias`, `remove_alias` and `merge` raise
`ValueError("tree node is read-only")`; change the vault instead. A node's name
is its full path (`회사/infra/network/router`), so it never collides with other
sources, whose names contain no `/`. Its kind comes from the namespace in
`context/tree.py` (`node_kind`), not from a stored choice, and nodes have no
aliases. `sync_tree(sphere, nodes)` replaces one sphere's rows in a transaction
(`context_tree_node`). Tree nodes carry no transcript lineage, so they are
skipped by origin recording and `policy_origins`.

## LLM policy lineage

Each write records the Sources whose content it carries in
`context_entry_origin` (ADR-046). A write without known lineage sets
`unknown_webex` to whether a Webex Source might exist, which the dictionary asks
the archive before its write transaction opens. `policy_origins()` reads entries
and origins at one point in time; an entry without an origin row, or flagged
unknown while Webex existed, makes the dictionary unknown lineage (fail-closed).
