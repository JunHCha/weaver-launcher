# Development

Server requires Python >=3.12 and uv. Run from the repository root:

```sh
uv sync --project server --locked
uv run --project server python -c 'import weaver'
uv run --project server python -m weaver.app --help
uv run --project server pytest
uv run --project server ruff check server
uv run --project server ruff format --check server
uv run --project server mypy server/src
```

Use Typer for the server CLI.

Commit `server/uv.lock`. Runtime dependencies belong in `project.dependencies`,
pytest in the `test` group, and lint/type tools in `dev` (which includes `test`).
Use Ruff E4/E7/E9/F/I/B/UP and its formatter, and mypy strict targeting Python 3.12.
Mypy configuration lives at the root so the command above loads it automatically.
Tests must not access real LLMs or user vaults.

### PostgreSQL

The server stores data in PostgreSQL 17 (ADR-054; psycopg 3, no ORM). Copy
`.env.example` to `.env` and set `WEAVER_POSTGRES_PASSWORD` (required, URL-safe
characters), then run `docker compose up -d` (only the `postgres` service starts;
data in the `weaver-postgres-data` volume, port on 127.0.0.1). The password is set
when the volume is created; changing it later needs `ALTER USER` in the database.
Point the server at it with `[database] url` or `WEAVER_DATABASE_URL`, then apply
schema changes with `uv run --project server python -m weaver.app db migrate`
(`db status` lists them). Migrations are `server/src/weaver/db/migrations/NNNN_name.sql`;
add a new file, never edit an applied one.

Store porting rules (SQLite file -> PostgreSQL, ADR-054 stage 2):

- A store subclasses `weaver.db.store.Store` and takes `Database | UnitOfWork`,
  never a path or a bare connection; its clock is the source's clock. With a
  `Database` each public method is its own transaction; with a `UnitOfWork` it
  joins that transaction as a savepoint. Writes go in `with self._write() as conn:`
  (or `self._tx()` for lock-free upserts), single-statement reads in `self._read()`,
  and reads that must see one point in time in `self._snapshot()` (read-only
  REPEATABLE READ). Module-level helpers take `conn`.
- Constructors do not write. The only exception is `MobileStore`, which creates
  `server_id`/`feed_epoch` on first start.
- `_write()` holds `pg_advisory_xact_lock(STORE_NAMESPACE, hashtext(lock_name))`,
  one name per former SQLite file. It replaces `BEGIN IMMEDIATE` and keeps commit
  order for counters (e.g. the phone feed `seq`). Inside a Unit of Work the lock
  is held until the UoW ends, so a UoW that writes several stores first calls
  `uow.lock_stores(*lock_names)` (takes them all, sorted, each within
  `lock_timeout`); the stores' own `_write()` locks are then re-entrant no-ops.
- Inside a UoW use only `Store(uow)`: a `Store(database)` write or read, a
  second `database.uow()` or a `database.connection()` on the same thread takes
  another pooled connection (can deadlock the pool) and does not see the unit's
  uncommitted writes. Tests raise `NestedUnitOfWork` for both
  (`NESTED_UOW_POLICY`, `NESTED_READ_POLICY` in `weaver.db.database`); the
  server processes (`api`, `worker`, `scheduler`) log it once per calling
  line (`warn_nested_units`); other CLIs allow it. The guard cannot see other threads or another
  `Database` object; a test that deliberately reads from outside an open unit
  wraps that read in `allow_nested_uow()`.
- Inside `_write()` never call another store's methods or slow I/O (files,
  network, LLM): the production pool has 4 connections.
- A writer waits at most `lock_timeout` (`Database(lock_timeout=30.0)`, like
  SQLite's busy timeout) for its store lock, then raises `StoreBusy` (a
  `psycopg.OperationalError`) and returns its connection; HTTP callers answer 503
  (retryable), the loop retries next tick.
- `%s` placeholders and dict rows (`row["col"]`). `INSERT OR IGNORE` -> `ON CONFLICT
  DO NOTHING`; `INSERT OR REPLACE` -> `ON CONFLICT (key) DO UPDATE SET ...`;
  `MAX(a, b)` -> `GREATEST`; integer flags -> `boolean`. Text sorts whose order is
  visible or hashed use `COLLATE "C"` (SQLite byte order).
- `rowid` order -> `row_id bigint GENERATED ALWAYS AS IDENTITY` and `ORDER BY row_id`;
  `AUTOINCREMENT`/`lastrowid` -> an identity column read with `RETURNING`.
  A sequence that readers bookmark (Fabric `seq`) is instead issued as
  `max + 1` under the store lock, so it has no gaps and never commits out of
  order.
- Instants the store writes are `timestamptz` from the store's clock (never SQL
  `now()`), converted back to the strings callers saw (`astimezone(UTC)`). Domain
  values keep their form: local day/month keys stay `text`, epoch seconds stay
  `double precision`.
- Queried JSON is `jsonb` (`Jsonb(value)`); a serialized document compared or
  served byte for byte stays `text`. `text`/`jsonb` reject NUL (`\u0000`) and
  `jsonb` rejects NaN/Infinity: clean columns fed by external input (LLM output,
  provider or phone error text) before storing, with `weaver.db.store.storable`.
- Catch `psycopg.Error` (or a precise subclass such as `psycopg.IntegrityError`)
  where `sqlite3.Error` was caught. Delete file chmod, WAL, `synchronous` and
  `fullfsync` code; there is no dual SQLite support.
- Tables are `<area>_<singular noun>` (`mobile_device`, `alert_ack`,
  `llm_call`); per-file `meta` tables become `<area>_meta`. Migration
  numbers: bundle A 0002-0003, B 0004, C 0005, D 0006.
- Each ported area adds its old file to `weaver.db.legacy.LEGACY_FILES`; servers
  refuse to start while that file exists without a `legacy_import` row, which the
  import command writes with `mark_imported(conn, area, at=...)`.
- Data import: insert identity columns with `OVERRIDING SYSTEM VALUE` and `setval`
  from SQLite's `sqlite_sequence` (above all `mobile_feed.seq`, the phone cursor);
  upsert `mobile_meta` over the values `MobileStore` created; check old rows
  against new CHECK constraints first.
- Switching a server over (once, ADR-054): unload or stop the launchd jobs and
  confirm `run`, `mobile serve`, `web` and any `shepherd serve` have all
  exited (old `mobile serve` and `web` do not hold `weaver.lock`; a
  `shepherd serve` left running holds the collector port, and then the new
  `weaver api` starts nothing at all), then `weaver db migrate`, then
  `weaver db import-sqlite --dry-run` (verifies in a transaction and rolls back),
  then `weaver db import-sqlite`. It reads `state_root`/`archive_root` read-only
  and refuses: leftover `-wal`/`-journal` files, a held `weaver.lock` (an old
  `run`) or a running `weaver worker` (its database lock), an old
  listener still answering (`[mobile]` port, web `--web-port`, default 8765),
  missing core files (fabric, context, summary, mobile, archive index), a
  dictionary bound to another archive, non-empty targets, an earlier import,
  unfinished re-extraction plans and rows the new constraints reject. It locks
  every target table, commits only after every table and the stores read back
  equal to values read straight from the old files and the old files are
  unchanged, and sets identity sequences only then. Keep the old files: they
  are the rollback (with the old release). Table mapping:
  `weaver.db.import_tables`; a rehearsal needs only a config whose roots point
  at copies and a database URL. A rehearsal on copies whose dictionary is
  bound to the real archive adds `--archive-copied-from <real archive path>`
  (rehearsal only; never use it for the real switch-over).
- Phone transport is HTTP only (`/mobile/v1`, ADR-054): `[mobile] transport =
  "files"` (or a `files` value in `[mobile.features]`) is a config error, a
  leftover `sync_root` is ignored with a warning, and files left in old
  Syncthing folders are never read or removed. Contract fixtures
  (`schema/mobile/fixtures`) are regenerated with
  `WEAVER_UPDATE_FIXTURES=1 ... pytest server/tests/mobile/test_fixtures.py`;
  Android tests read the same files.
- Execution (ADR-054 stage 3): `weaver worker` runs jobs (`weaver.jobs`), one
  worker per database (session advisory lock; a second exits 3), with a thread
  per lane (`llm` 1, `wiki` 1, `default` 1). `weaver scheduler` turns schedules
  (interval or `daily_at` in `[time] timezone`) into jobs. Both stop on
  SIGTERM/SIGINT and log to `log_root/weaver-<process>.log` (commands without
  a process name write `weaver.log`). Start a server with `weaver api`,
  `weaver worker` and `weaver scheduler` (`install-agent` installs one
  LaunchAgent each; `weaver status [--json]` reads the worker (from `pg_locks`,
  never taking the worker lock), the LLM gate, the jobs and the Sources per
  state from the database). There is no `weaver run`. Job kinds and schedules are
  registered in `weaver.jobs.service` and `weaver.work.assemble`: a stored
  capture registers `source.interpret` in its own unit, which registers
  `source.summarize`; each handler marks its stage `running` first
  (`StageRuns.begin`). `pipeline.reconcile` (5 minutes, each worker start)
  queues Sources that are neither final nor queued nor summarized (final: the
  newest `interpret`/`summarize` row of `pipeline_stage_run` is `summarize`
  done, or `failed` with no unfinished `source.*` job;
  `weaver.tracking.sources`, also the read model of `/api/sources`, `weaver
  status` and `sources retry/reprocess`). `db import-sqlite` turns the old
  finished Sources into `summarize` rows (and decided reviews into
  `review`/`approve`/`fabric` rows), so they are never processed again; the
  scheduler's gate
  watcher registers `llm.gate_probe`. Every LLM call of the worker goes through
  one `weaver.work.gate.GatedLlm` (policy, then the `llm_gate` row, then the
  process LLM mutex, so the `llm` and `wiki` lanes never call at once). A phone
  Verdict is recorded in its request (`weaver.work.reviews`): a rejection is
  finished there, an approval or edit becomes `RECEIVED` plus a `review.apply`
  job (`llm` lane) that writes the dictionary, Fabric, review `APPLIED`,
  operation, stages and progress item in one UoW (`APPLY_LOCKS`) and writes
  the summary file after the commit (`uow.after_commit`; repaired by
  `restore_summaries`). A stopped approval is retried only by `weaver jobs
  retry <id>`. Every UoW that writes the Fabric registers `wiki.compile`
  (`wiki` lane; also every `[wiki] interval_seconds` and daily 00:01) and
  `action.derive` (`Database.on_write` hook installed by `install_followups`);
  an approval also registers `alert.detect`; `alert.retention` runs hourly.
  Offline commands that change worker data (including `wiki-rebind`) hold `weaver.instance_lock.server_stopped` (refused
  while a worker or an old `run` is up). Handlers raise `Defer(run_after)` (no attempt spent),
  `HoldJob(detail, reason="gate"|"policy"|"manual")` (`LlmGateClosed` is the
  gate hold; reopening the gate releases only gate holds) or
  `PermanentJobError`; `register(kind, handler, on_exhausted=...)` runs a
  callback in the UoW that records the final failure (callback first, then the
  job row). A failing callback parks the job (`hold_reason = 'exhaust'`, no lane
  held) and is retried with backoff; after 3 failures the job fails without it
  (`exhaustion_unhandled`, event `job.exhaustion_unhandled`). Closing the LLM gate
  stops the `llm` and `wiki` lanes.
- LLM calls (ADR-054 stage 3): every call is one `llm_call` row, written only by
  `weaver.llm.ledger.Ledger` built from the `Database` (its own transaction,
  never a business UoW): `pending` before anything is sent (no record, no call),
  then `succeeded` or the error code. Limits are computed from the rows
  (`weaver.tracking.llm.LlmCalls`): the UTC month's `charged_nano`, the CLI
  day cap from `cli_day` rows except `rate_limited`/`usage_limited`, the day's
  `timeout` rows for the Wiki pause. Each worker start (and an hourly job)
  marks `pending` rows older than `longest_call(cli_max_runtime_seconds)`
  `abandoned` (they keep their reservation and slot). A call record cannot start inside an open UoW
  (`CallInsideTransaction`, in production too, whatever the nested guard says):
  call the LLM before opening the unit that stores the result. If the outcome
  cannot be written (`Ledger.settle` retries briefly) the caller still gets the
  result and the row stays `pending`. Listings and statistics read only
  `REAL_CALL` rows (not import adjustments or untracked slots); the limits count
  every row. Each purpose's system prompt is declared in
  `weaver.llm.prompts.REGISTRY` (template with `SLOT` for per-call fragments);
  a new purpose or prompt constant is added there (a test checks every literal
  purpose passed to `generate_json`/`generate_text`). The template hash is the
  `prompt_version`; prompt bodies are never stored. Code that starts work for a
  Source wraps it in `weaver.tracking.llm.call_context(source_id=, stage=)`.
- Each process opens one pool: CLIs use `weaver.db.cli.open_database(settings)`
  (refuses missing config, unreachable servers, mismatched schemas and unimported
  SQLite state without printing the URL) and pass the `Database` down. Tests use
  `database`, or `databases(state_root)` when one test simulates several servers.

Tests that use the `database`/`database_url` fixtures start a temporary cluster
once per session with `initdb` (`WEAVER_TEST_PG_BINDIR`, Homebrew
`postgresql@17`, then `PATH`) and give each test a fresh migrated database;
`WEAVER_TEST_DATABASE_URL` uses an existing server instead. Other tests do not
need PostgreSQL.

Local setup rationale is in `docs/guides/server-development.md`; domain decisions
are in `docs/domain/decisions/` (these shared local folders are not committed).

## Web

Node 22 and pnpm 10.4 are required. Run from the repository root:

```sh
pnpm --dir web install --frozen-lockfile
pnpm --dir web tokens:check
pnpm --dir web lint
pnpm --dir web typecheck
pnpm --dir web test
pnpm --dir web build
```

Run the UI with `pnpm --dir web build && uv run --project server python -m weaver.app api`
(one process: phone API on `[mobile] bind`, web UI on 127.0.0.1:8765, collector
capture listener on `[shepherds.courier]`); captures are processed by
`python -m weaver.app worker`, and `python -m weaver.app scheduler` registers
the periodic jobs. For development, start the server and
`pnpm --dir web dev` (API proxy to the loopback UI listener).

## Android

Requires JDK 21 and an Android SDK with `platforms;android-36` (set `ANDROID_HOME` or
`android/local.properties`). Run from `android/`:

```sh
./gradlew assembleDebug lint testDebugUnitTest
```

Kotlin models in `android/app/src/main/kotlin/.../schema/` are hand-written
kotlinx.serialization classes; unit tests validate them against the repository-root
`schema/` files, so regenerate the schema first and update the models in the same change.
Release signing reads the key from `~/.config/weaver/android/` and passwords from
`WEAVER_ANDROID_*` environment variables; never commit keys, passwords or their copies.
Version rationale and signing procedures are in `docs/guides/android-development.md` and
`docs/guides/android-signing.md` (local only).

## Launcher

`launcher/` is the Weaver home screen app for the Fold. It is a standalone Gradle project: it shares
no settings, version catalog or code with `android/` or anything else in the repository, and must
stay that way. Same toolchain needs as Android (JDK 21, `platforms;android-36`). Run from `launcher/`:

```sh
./gradlew assembleDebug lint testDebugUnitTest
```

List, switch and calendar rules are plain Kotlin (`apps/AppModel.kt`, `dock/Dock.kt`,
`calendar/CalendarModel.kt`) with JVM tests. `ui/LauncherScreenTest` renders the real screens under
Robolectric with fake app and calendar sources; add `-Dweaver.screenshotDir=<dir>` to save a PNG of
each screen. The UI text is English. It has no release signing config; never add keys or passwords.
CI does not build it.

## CI

PR validation relies on the worker passing the local checks above before opening a PR.
`.github/workflows/ci.yml` runs full verification when preparing release notes, via
manual `workflow_dispatch` or a release tag push matching `v*`. PRs, branch pushes
(including main) and schedules do not trigger CI. Every run includes server checks
on Ubuntu and macOS arm64 with Python 3.12, the pinned uv, `server/uv.lock`
and PostgreSQL 17 binaries for test clusters
(plus a check that `weaver.schema.export` matches committed `schema/*.schema.json`),
a web job on Ubuntu with Node 22 (locked pnpm install, token freshness,
lint, types, tests and static export),
and Android `./gradlew --no-daemon lint testDebugUnitTest assembleDebug`.
The macOS job checks compatibility, not performance. `CI result` always
runs and fails if any verification job is skipped, failed or cancelled; do not
require it on PRs, where no CI run is expected.
Pin new actions to a full commit SHA with the tag in a comment; CI uses no secrets.
