"""`weaver sources reprocess` discards a failed Source's derived artifacts.

Only Spinner results and the pipeline item are deleted and the Source is
reset as `sources retry` resets it (a new ``interpret`` attempt waits; its
stage rows are backed up and kept); everything else stays byte- or
row-identical. Apply backs up what it changes, needs a stopped server and
confirmation, stops safely part-way (Sources stay failed until a rerun
finishes) and a rebuilt card is newer than the one the phone keeps. Synthetic data under tmp_path and PostgreSQL, and a
fake LLM only.
"""

import json

import pytest
from server.tests.fake_responses import fixture_response
from server.tests.harness.loop import capture as commit_capture
from server.tests.harness.loop import manifest, start
from typer.testing import CliRunner

from weaver.app import cli
from weaver.archive import ArchiveIndex
from weaver.config import load_config
from weaver.instance_lock import EXIT_ALREADY_RUNNING, InstanceLock
from weaver.llm.errors import RateLimited
from weaver.llm.policy import LlmPolicy
from weaver.runtime import source_reprocess
from weaver.tracking.sources import SourceStates
from weaver.tracking.stages import StageRuns
from weaver.work.assemble import Plugins
from weaver.work.sources import close_stage


class _AnyOrigin:
    def resolve(self, source_id):
        return ("call", None)


class FakeLlm:
    model = "fake"

    def __init__(self, limited=False):
        self.limited = limited
        self.tasks = []

    def generate_json(self, task, system, user, schema):
        self.tasks.append(task)
        if self.limited:
            raise RateLimited()
        assert task == "loom.summary"
        return fixture_response(
            schema, {"script": "원문", "body": "요약", "questions": []}
        )

    def generate_text(self, task, system, user):
        raise AssertionError(task)


def tick(database, config, client):
    policy = LlmPolicy(
        _AnyOrigin(), shared_sources=lambda: (), webex_present=lambda: False
    )
    # A worker start: start-up repair, then every ready job.
    start(config, database, Plugins(client=client, policy=policy)).tick()


def capture(database, config, number):
    cap = f"cap_01ARZ3NDEKTSV4RRFFQ69G5FA{number}"
    data = f"synthetic text {number}".encode()
    received = manifest(
        cap,
        data,
        captured_at=f"2026-01-0{number + 1}T00:00:00Z",
        hints={"counterpart": "홍길동"},
    )
    commit_capture(config, database, received, data)


def card(database, sid):
    """The pipeline item the phone reads for ``sid``."""
    rows = pg(database, "SELECT payload FROM pipeline_item WHERE source_id=%s", sid)
    return json.loads(rows[0]["payload"]) if rows else None


PACKAGE = (
    "INSERT INTO summary_package (id, revision, package, script)"
    " VALUES ('pkg', 1, %s, 'script')"
)
THREAD = (
    "INSERT INTO fabric_thread (seq, thread_id, payload)"
    " SELECT COALESCE(max(seq), 0) + 1, 'thr', %s FROM fabric_thread"
)


def pg(database, sql, *args):
    with database.connection() as conn:
        cursor = conn.execute(sql, args)
        return cursor.fetchall() if cursor.description else []


STAGE_ROWS = "SELECT * FROM pipeline_stage_run WHERE source_id=%s ORDER BY id"


def finish(database, sid, state="failed", code="RateLimited"):
    """Close the Source's open interpret/summarize attempt (or a new summarize
    attempt) as the worker finally does: failed with ``code``, or done."""
    with database.uow() as uow:
        stages = StageRuns(uow.conn, uow.clock)
        open_runs = [
            run
            for run in stages.for_source(sid)
            if run.stage in ("interpret", "summarize")
            and run.state in ("waiting", "running", "held")
        ]
        stage = open_runs[-1].stage if open_runs else "summarize"
        close_stage(stages, sid, stage, state, code=code)


def tree(root):
    """Every file's bytes, including SQLite sidecars."""
    return {
        str(p.relative_to(root)): p.read_bytes() if p.is_file() else None
        for p in sorted(root.rglob("*"))
    }


class World:
    """Two Sources stopped as failed/RateLimited after a real Spinner run."""

    def __init__(self, tmp_path, database, monkeypatch):
        monkeypatch.setenv("WEAVER_DATABASE_URL", database.url)
        self.root = tmp_path
        self.database = database
        self.config_file = tmp_path / "config.toml"
        self.config_file.write_text(
            "\n".join(
                f'{key}_root = "{key}"' for key in ("archive", "vault", "state", "log")
            )
        )
        self.config = load_config(self.config_file, init_directories=True)
        self.state = self.config.state_root
        capture(database, self.config, 0)
        capture(database, self.config, 1)
        tick(self.database, self.config, FakeLlm(limited=True))
        self.states = SourceStates(database)
        self.ids = ArchiveIndex(database).source_ids()
        # Their jobs failed (attempts used up), and their stages with them.
        pg(database, "UPDATE job SET state = 'failed' WHERE kind LIKE 'source.%%'")
        for sid in self.ids:
            finish(database, sid)

    def invoke(self, *args, input=None):
        return CliRunner().invoke(
            cli,
            ["sources", "reprocess", "--config", str(self.config_file), *args],
            input=input,
        )

    def derived(self, sid):
        return {
            "stages": pg(self.database, STAGE_ROWS, sid),
            "spinner": pg(
                self.database, "SELECT * FROM spinner_result WHERE source_id=%s", sid
            ),
            "pipeline": pg(
                self.database,
                "SELECT source_id, payload FROM pipeline_item WHERE source_id=%s",
                sid,
            ),
        }

    def kept(self):
        """Everything reprocess must leave byte- or row-identical."""
        files = {
            name: data
            for name, data in tree(self.root).items()
            if not name.startswith("state/backups")
            and not name.endswith(("-wal", "-shm", "weaver.lock"))
        }
        attempts = pg(self.database, "SELECT * FROM spinner_attempt ORDER BY id")
        archive = pg(self.database, "SELECT * FROM archive_source ORDER BY row_id")
        return files, attempts, archive

    def backup(self):
        (path,) = (self.state / "backups").iterdir()
        return path


@pytest.fixture
def world(tmp_path, database, monkeypatch):
    return World(tmp_path, database, monkeypatch)


def test_preview_reports_every_store_and_writes_nothing(world):
    before = tree(world.root), world.kept(), [world.derived(s) for s in world.ids]
    stage_rows = sum(len(world.derived(s)["stages"]) for s in world.ids)
    result = world.invoke()
    assert result.exit_code == 0, result.output
    for line in (
        "Eligible Sources: 2",
        "RateLimited: 2",
        "Captured range: 2026-01-01T00:00:00+00:00 .. 2026-01-02",
        "Sources to reset: 2",
        f"pipeline_stage_run rows to back up (kept): {stage_rows}",
        "spinner_result rows to delete: 2",
        "pipeline_item rows to delete: 2",
        "Estimated LLM calls to rebuild review documents: 2 ",
    ):
        assert line in result.output
    assert (tree(world.root), world.kept(), [world.derived(s) for s in world.ids]) == (
        before
    )


def restore(world, backup):
    """The manual procedure, run with the server stopped: the stage rows of
    the targets are put back as they were (the reset's new attempts go)."""
    rows = json.loads((backup / "stage_runs.json").read_text())
    pg(
        world.database,
        "DELETE FROM pipeline_stage_run WHERE source_id = ANY(%s)",
        [
            t["source_id"]
            for t in json.loads((backup / "manifest.json").read_text())["targets"]
        ],
    )
    for row in rows:
        columns = ", ".join(row)
        marks = ", ".join(["%s"] * len(row))
        pg(
            world.database,
            f"INSERT INTO pipeline_stage_run ({columns}) OVERRIDING SYSTEM VALUE"
            f" VALUES ({marks})",
            *row.values(),
        )
    for table, key, filename in (
        ("spinner_result", "source_id, version", "spinner_results.json"),
        ("pipeline_item", "source_id", "pipeline_items.json"),
    ):
        for row in json.loads((backup / filename).read_text()):
            columns = ", ".join(row)
            marks = ", ".join(["%s"] * len(row))
            updates = ", ".join(f"{name}=excluded.{name}" for name in row)
            pg(
                world.database,
                f"INSERT INTO {table} ({columns}) VALUES ({marks})"
                f" ON CONFLICT ({key}) DO UPDATE SET {updates}",
                *row.values(),
            )


def test_apply_cleans_two_stores_resets_the_source_and_can_be_restored(world):
    first, second = world.ids
    original, other = world.derived(first), world.derived(second)
    assert all(original.values())
    kept = world.kept()
    result = world.invoke("--apply", "--limit", "1", input="y\n")
    assert result.exit_code == 0, result.output
    cleaned = world.derived(first)
    assert (cleaned["spinner"], cleaned["pipeline"]) == ([], [])
    # Every stage row stays; a new interpret attempt waits for the repair.
    assert cleaned["stages"][:-1] == original["stages"]
    added = cleaned["stages"][-1]
    assert (added["stage"], added["state"], added["error_code"]) == (
        "interpret",
        "waiting",
        None,
    )
    assert world.states.of([first])[first].state == "processing"
    assert world.derived(second) == other
    assert world.kept() == kept

    backup = world.backup()
    assert f"Backup: {backup}" in result.output

    manifest = json.loads((backup / "manifest.json").read_text())
    assert [t["source_id"] for t in manifest["targets"]] == [first]
    restore(world, backup)
    assert world.derived(first) == original
    assert world.derived(second) == other


@pytest.mark.parametrize("answer", ["n\n", ""])
def test_declined_confirmation_changes_nothing_and_deletes_the_backup(world, answer):
    before = [world.derived(sid) for sid in world.ids]
    result = world.invoke("--apply", input=answer)
    assert result.exit_code != 0
    assert "거절, 백업 삭제" in result.output
    assert [world.derived(sid) for sid in world.ids] == before
    assert list((world.state / "backups").iterdir()) == []


def test_backup_failing_part_way_leaves_no_partial_copy(world, monkeypatch):
    before = [world.derived(sid) for sid in world.ids]
    write = source_reprocess._write_private

    def disk_full(path, data):
        if path.name == "manifest.json":
            raise OSError("disk full")
        write(path, data)

    monkeypatch.setattr(source_reprocess, "_write_private", disk_full)
    result = world.invoke("--apply", input="y\n")
    assert result.exit_code == 1, result.output
    assert [world.derived(sid) for sid in world.ids] == before
    assert list((world.state / "backups").iterdir()) == []


def test_backup_failure_changes_nothing(world):
    before = [world.derived(sid) for sid in world.ids]
    (world.state / "backups").write_text("not a directory")
    result = world.invoke("--apply", input="y\n")
    assert result.exit_code == 1, result.output
    assert "Delete these artifacts" not in result.output
    assert [world.derived(sid) for sid in world.ids] == before


@pytest.mark.parametrize("protection", ["done", "package", "thread"])
def test_protected_sources_are_excluded_before_the_limit(world, protection):
    first, second = world.ids
    if protection == "done":
        finish(world.database, first, "done")
    elif protection == "package":
        pg(world.database, PACKAGE, json.dumps({"source_id": first}))
    else:
        pg(world.database, THREAD, json.dumps({"source_id": first}))
    before = world.derived(first)
    result = world.invoke("--apply", "--limit", "1", input="y\n")
    assert result.exit_code == 0, result.output
    assert second in result.output and first not in result.output
    assert world.derived(first) == before
    assert world.derived(second)["spinner"] == []


def test_apply_is_refused_while_the_server_holds_the_lock(world):
    before = [world.derived(sid) for sid in world.ids]
    with InstanceLock(world.state / "weaver.lock"):
        result = world.invoke("--apply", input="y\n")
        assert result.exit_code == EXIT_ALREADY_RUNNING
        assert "before applying reprocess." in result.output
        assert world.invoke().exit_code == 0
    assert [world.derived(sid) for sid in world.ids] == before
    assert not (world.state / "backups").exists()


def test_reprocessed_source_is_spun_again_and_gets_a_review_package(database, world):
    first = world.ids[0]
    stages = (
        "SELECT count(*) AS n FROM spinner_attempt WHERE source_id=%s AND stage='parse'"
    )
    assert pg(database, stages, first) == [{"n": 1}]
    assert world.invoke("--apply", "--limit", "1", input="y\n").exit_code == 0
    client = FakeLlm()
    tick(database, world.config, client)
    assert client.tasks == ["loom.summary"]
    assert pg(database, stages, first) == [{"n": 2}]
    (row,) = pg(database, "SELECT package FROM summary_package")
    assert json.loads(row["package"])["source_id"] == first
    assert world.states.counts() == {"done": 1, "failed": 1}
    assert card(database, first)["status"] == "review"


@pytest.mark.parametrize("stage", ["items", "results", "sources"])
def test_failure_part_way_keeps_sources_failed_and_rerun_finishes(
    world, monkeypatch, stage, database
):
    tables = {
        "items": "pipeline_item",
        "results": "spinner_result",
        "sources": "pipeline_stage_run",
    }
    action = "INSERT" if stage == "sources" else "DELETE"
    pg(
        world.database,
        "CREATE FUNCTION reject() RETURNS trigger LANGUAGE plpgsql AS"
        " $$ BEGIN RAISE EXCEPTION 'test'; END $$",
    )
    pg(
        world.database,
        f"CREATE TRIGGER reject BEFORE {action} ON {tables[stage]}"
        " FOR EACH ROW EXECUTE FUNCTION reject()",
    )
    result = world.invoke("--apply", input="y\n")
    assert result.exit_code == 1, result.output
    assert "apply stopped" in result.output and "Backup:" in result.output
    assert world.states.counts() == {"failed": 2}
    if stage == "sources":
        assert "spinner results deleted: 2" in result.output
    pg(world.database, f"DROP TRIGGER reject ON {tables[stage]}")
    result = world.invoke("--apply", input="y\n")
    assert result.exit_code == 0, result.output
    assert world.states.counts() == {"processing": 2}
    for sid in world.ids:
        derived = world.derived(sid)
        assert (derived["spinner"], derived["pipeline"]) == ([], [])


def test_llm_estimate_counts_correction_calls_for_long_or_unknown_scripts(
    world, database
):
    first, second = world.ids
    [row] = pg(
        world.database, "SELECT parsed FROM spinner_result WHERE source_id=%s", first
    )
    parsed = json.loads(row["parsed"]) | {"text": "가" * 30001, "segments": []}
    pg(
        world.database,
        "UPDATE spinner_result SET parsed=%s WHERE source_id=%s",
        json.dumps(parsed),
        first,
    )
    pg(world.database, "DELETE FROM spinner_result WHERE source_id=%s", second)
    result = world.invoke()
    assert "review documents: 3..4 " in result.output, result.output


def test_damaged_spinner_cache_is_deleted_not_an_obstacle(world, database):
    pg(
        world.database,
        "UPDATE spinner_result SET parsed='not json' WHERE source_id=%s",
        world.ids[0],
    )
    result = world.invoke("--apply", input="y\n")
    assert result.exit_code == 0, result.output
    assert "review documents: 2..3 " in result.output
    assert world.states.counts() == {"processing": 2}


@pytest.mark.parametrize(
    "store, sql, label, option",
    [
        ("summary", PACKAGE, "package", "--allow-unreadable-packages"),
        ("fabric", THREAD, "Fabric", "--allow-unreadable-threads"),
    ],
)
def test_unreadable_protection_rows_refuse_apply(world, store, sql, label, option):
    pg(world.database, sql, "not json")
    before = [world.derived(sid) for sid in world.ids]
    result = world.invoke()
    assert result.exit_code == 0, result.output
    assert f"Unreadable {label} rows: 1 skipped" in result.output
    result = world.invoke("--apply", input="y\n")
    assert result.exit_code == 1, result.output
    assert f"refusing to apply with unreadable {label} rows" in result.output
    assert [world.derived(sid) for sid in world.ids] == before
    assert not (world.state / "backups").exists()
    result = world.invoke("--apply", option, input="y\n")
    assert result.exit_code == 0, result.output
    assert world.states.counts() == {"processing": 2}


def test_preview_explains_each_excluded_source_id(world):
    first, second = world.ids
    pg(world.database, THREAD, json.dumps({"source_id": first}))
    result = world.invoke("--source-id", first, "--source-id", "src_typo")
    assert result.exit_code == 0, result.output
    assert f"Excluded {first}: has a Fabric Thread" in result.output
    assert "Excluded src_typo: no processing record" in result.output


def test_apply_replans_after_acquiring_the_lock(world, monkeypatch):
    first = world.ids[0]
    acquire = InstanceLock.__enter__

    def change_then_acquire(lock):
        # The server finishes a Source just before it stops.
        finish(world.database, first, "done")
        return acquire(lock)

    monkeypatch.setattr(InstanceLock, "__enter__", change_then_acquire)
    before = world.derived(first)["spinner"]
    result = world.invoke("--apply", input="y\n")
    assert result.exit_code == 0, result.output
    assert "Eligible Sources: 1 " in result.output
    assert world.derived(first)["spinner"] == before


def test_rebuilt_card_is_newer_than_the_one_the_phone_keeps(database, world):
    first = world.ids[0]
    pg(
        database,
        "UPDATE pipeline_item SET payload ="
        " jsonb_set(payload::jsonb, '{revision}', to_jsonb(%s::int))::text"
        " WHERE source_id=%s",
        7,
        first,
    )
    kept = card(database, first)
    assert kept["revision"] == 7
    assert world.invoke("--apply", "--limit", "1", input="y\n").exit_code == 0
    tick(database, world.config, FakeLlm())
    rebuilt = card(database, first)
    # PipelineStore.merge accepts only a higher revision of the same capture.
    assert rebuilt["status"] == "review"
    assert rebuilt["revision"] > kept["revision"]
    assert rebuilt["capture_id"] == kept["capture_id"]


def test_revision_floor_never_goes_down_when_applied_again(world, database):
    first = world.ids[0]
    floor = "SELECT revision FROM pipeline_revision_floor WHERE source_id=%s"
    for revision, expected in ((9, 9), (2, 9), (12, 12)):
        pg(
            world.database,
            "INSERT INTO pipeline_item (source_id, payload) VALUES (%s, %s)"
            " ON CONFLICT (source_id) DO UPDATE SET payload=excluded.payload",
            first,
            json.dumps({"revision": revision}),
        )
        finish(world.database, first)
        result = world.invoke("--apply", "--source-id", first, input="y\n")
        assert result.exit_code == 0, result.output
        assert pg(world.database, floor, first) == [{"revision": expected}]
