# Fabric

Fabric is an append-only log of `Thread` rows in PostgreSQL (`fabric_thread`,
`FabricStore(database)`). Only facts a person approved, or wrote by hand, enter
it. The store assigns `seq` as `max(seq) + 1` while it holds the `fabric` store
lock until commit, so seqs have no gaps and a lower seq is never committed after
a higher one; consumers keep a `seq` bookmark and read
`ThreadQuery(after_seq=...)` without ever skipping a Thread.

- `FabricStore.append(drafts)` is atomic and idempotent by `thread_id`: an
  identical replay returns the original rows, different content for an existing
  ID raises `ThreadConflict`. References (`resolves`, `blocked_by`, `retracts`,
  tag-correction `target`) must name existing rows, requests where required, and
  may not form a cycle. Triggers reject UPDATE, DELETE and TRUNCATE.
- `executes` names the Thread an Action executed and may not point at another
  `실행`, a tag correction or a rejection. A `실행` Thread records an Action's
  result (`actor=system`), not a business fact: `entries()` skips it unless the
  query sets `include_executions` or asks for `kind="실행"`, and `state()`,
  `contact_statistics()` and the wiki code ignore it too.
- `entries(query)` returns rows ordered by occurrence time. Tags are the
  effective tags: tag corrections are applied without changing the original row.
- `state.project(tag, threads)` computes the current `deadline`, `schedule` and
  `status` values (last value) and the assignee set (add/remove operations) of a
  tag from active threads, plus its unresolved requests. A retracted thread, a
  retraction itself, tag corrections and rejections contribute nothing.

`amends` is a human decision changing one request's deadline (ISO calendar date).
It names an existing request fact; schedules continue to use `updates` exclusively.
The amendment is history in read views. Effective request deadlines start from the original value and fold active amendments
in append seq order, independent of occurrence/recording clock skew; a retraction restores the preceding value.
`FabricStore.edit(build)` validates and appends against one serialized snapshot;
`build` runs under the write lock and must not call other stores.
A private `fabric_meta` epoch, written with the first Thread, identifies this
database generation for view bookmarks (an empty log reports `empty`).
