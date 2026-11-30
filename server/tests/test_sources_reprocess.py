"""Reprocess tests: synthetic data under tmp_path and a fake LLM only."""

import hashlib
import json
import sqlite3
import threading
from contextlib import closing

import pytest
from server.tests.fake_responses import fixture_response
from typer.testing import CliRunner

from weaver.app import cli
from weaver.config import load_config
from weaver.llm.errors import RateLimited
from weaver.llm.policy import LlmPolicy
from weaver.runtime import source_reprocess
from weaver.runtime.assemble import Plugins, build_runtime
from weaver.runtime.ledger import RuntimeLedger
from weaver.runtime.loop import EXIT_ALREADY_RUNNING, InstanceLock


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
    runtime = build_runtime(
        config, database=database, plugins=Plugins(client=client, policy=policy)
    )
    runtime._tick(threading.Event())


def capture(config, number):
    cap = f"cap_01ARZ3NDEKTSV4RRFFQ69G5FA{number}"
    data = f"synthetic text {number}".encode()
    manifest = {
        "schema_version": 1,
        "capture_id": cap,
        "kind": "text",
        "channel": "share_text",
        "captured_at": f"2026-01-0{number + 1}T00:00:00Z",
        "occurred_at": None,
        "payload": cap + ".txt",
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "hints": {"counterpart": "홍길동"},
    }
    (config.courier.outbox / manifest["payload"]).write_bytes(data)
    (config.courier.outbox / (cap + ".json")).write_text(json.dumps(manifest))


def query(path, sql, *args):
    with closing(sqlite3.connect(path)) as db, db:
        return db.execute(sql, args).fetchall()


def tree(root):
    """Every file's bytes, including SQLite sidecars."""
    return {
        str(p.relative_to(root)): p.read_bytes() if p.is_file() else None
        for p in sorted(root.rglob("*"))
    }


class World:
    """Two Sources stopped as failed/RateLimited after a real Spinner run."""

    def __init__(self, tmp_path, database):
        self.root = tmp_path
        self.database = database
        self.config_file = tmp_path / "config.toml"
        self.config_file.write_text(
            "\n".join(
                f'{key}_root = "{key}"'
                for key in ("sync", "archive", "vault", "state", "log")
            )
        )
        self.config = load_config(self.config_file, init_directories=True)
        self.state = self.config.state_root
        capture(self.config, 0)
        capture(self.config, 1)
        tick(self.database, self.config, FakeLlm(limited=True))
        self.ledger = RuntimeLedger(self.state / "runtime.sqlite3")
        self.ids = [
            sid
            for (sid,) in query(
                self.config.archive_root / "index.sqlite3",
                "SELECT source_id FROM sources ORDER BY rowid",
            )
        ]
        for sid in self.ids:
            self.ledger.record(sid, "failed", attempts=20, error_class="RateLimited")
        self.projections = self.config.courier.proposals / "pipeline"

    def invoke(self, *args, input=None):
        return CliRunner().invoke(
            cli,
            ["sources", "reprocess", "--config", str(self.config_file), *args],
            input=input,
        )

    def derived(self, sid):
        return {
            "runtime": query(
                self.state / "runtime.sqlite3",
                "SELECT * FROM sources WHERE source_id=?",
                sid,
            ),
            "spinner": query(
                self.state / "spinner.sqlite3",
                "SELECT * FROM results WHERE source_id=?",
                sid,
            ),
            "pipeline": query(
                self.state / "pipeline.sqlite3",
                "SELECT * FROM items WHERE source_id=?",
                sid,
            ),
            "projection": (self.projections / f"{sid}.json").read_bytes()
            if (self.projections / f"{sid}.json").exists()
            else None,
        }

    def kept(self):
        """Everything reprocess must leave byte- or row-identical."""
        changed = {
            "state/runtime.sqlite3",
            "state/spinner.sqlite3",
            "state/pipeline.sqlite3",
        }
        files = {
            name: data
            for name, data in tree(self.root).items()
            if name not in changed
            and not name.startswith(("state/backups", "sync/proposals/pipeline/"))
            and not name.endswith(("-wal", "-shm", "weaver.lock"))
        }
        attempts = query(self.state / "spinner.sqlite3", "SELECT * FROM attempts")
        return files, attempts

    def backup(self):
        (path,) = (self.state / "backups").iterdir()
        return path


@pytest.fixture
def world(tmp_path, database):
    return World(tmp_path, database)


def test_preview_reports_every_store_and_writes_nothing(world):
    before = tree(world.root)
    result = world.invoke()
    assert result.exit_code == 0, result.output
    for line in (
        "Eligible Sources: 2",
        "RateLimited: 2",
        "Captured range: 2026-01-01T00:00:00+00:00 .. 2026-01-02",
        "runtime.sqlite3 sources rows to reset: 2",
        "spinner.sqlite3 results rows to delete: 2",
        "pipeline.sqlite3 items rows to delete: 2",
        "pipeline projection files to delete: 2",
        "Estimated LLM calls to rebuild review documents: 2 ",
    ):
        assert line in result.output
    assert tree(world.root) == before


def restore(world, backup):
    """The documented manual procedure, run with the server stopped."""
    for database, table, filename in (
        ("runtime", "sources", "runtime_sources.json"),
        ("spinner", "results", "spinner_results.json"),
        ("pipeline", "items", "pipeline_items.json"),
    ):
        with closing(sqlite3.connect(world.state / f"{database}.sqlite3")) as db, db:
            for row in json.loads((backup / filename).read_text()):
                columns = ", ".join(row)
                marks = ", ".join("?" * len(row))
                db.execute(
                    f"INSERT OR REPLACE INTO {table} ({columns}) VALUES ({marks})",
                    list(row.values()),
                )
    for path in (backup / "projections").iterdir():
        (world.projections / path.name).write_bytes(path.read_bytes())


def test_apply_cleans_four_stores_keeps_the_rest_and_can_be_restored(world):
    first, second = world.ids
    original, other = world.derived(first), world.derived(second)
    assert all(original.values())
    kept = world.kept()
    result = world.invoke("--apply", "--limit", "1", input="y\n")
    assert result.exit_code == 0, result.output
    cleaned = world.derived(first)
    assert (cleaned["spinner"], cleaned["pipeline"], cleaned["projection"]) == (
        [],
        [],
        None,
    )
    assert cleaned["runtime"][0][1:6] == ("retry", None, 0, 0, None)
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
        world.ledger.record(first, "done")
    elif protection == "package":
        query(
            world.state / "summary.sqlite3",
            "INSERT INTO packages VALUES ('pkg', 1, ?, 'script')",
            json.dumps({"source_id": first}),
        )
    else:
        query(
            world.state / "fabric.sqlite3",
            "INSERT INTO threads(thread_id, payload) VALUES ('thr', ?)",
            json.dumps({"source_id": first}),
        )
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
    stages = "SELECT count(*) FROM attempts WHERE source_id=? AND stage='parse'"
    spinner = world.state / "spinner.sqlite3"
    assert query(spinner, stages, first) == [(1,)]
    assert world.invoke("--apply", "--limit", "1", input="y\n").exit_code == 0
    client = FakeLlm()
    tick(database, world.config, client)
    assert client.tasks == ["loom.summary"]
    assert query(spinner, stages, first) == [(2,)]
    ((package,),) = query(
        world.state / "summary.sqlite3", "SELECT package FROM packages"
    )
    assert json.loads(package)["source_id"] == first
    assert world.ledger.counts() == {"done": 1, "failed": 1}
    item = json.loads((world.projections / f"{first}.json").read_text())
    assert item["status"] == "review"


@pytest.mark.parametrize("stage", ["projection", "items", "results", "sources"])
def test_failure_part_way_keeps_sources_failed_and_rerun_finishes(
    world, monkeypatch, stage
):
    databases = {"items": "pipeline", "results": "spinner", "sources": "runtime"}
    if stage == "projection":

        def fail(paths, done):
            raise PermissionError()

        monkeypatch.setattr(source_reprocess, "_remove", fail)
    else:
        path = world.state / f"{databases[stage]}.sqlite3"
        action = "UPDATE" if stage == "sources" else "DELETE"
        query(
            path,
            f"CREATE TRIGGER reject BEFORE {action} ON {stage}"
            " BEGIN SELECT RAISE(ABORT, 'test'); END",
        )
    result = world.invoke("--apply", input="y\n")
    assert result.exit_code == 1, result.output
    assert "apply stopped" in result.output and "Backup:" in result.output
    assert world.ledger.counts() == {"failed": 2}
    if stage == "sources":
        assert "spinner results deleted: 2" in result.output
    if stage == "projection":
        monkeypatch.undo()
    else:
        query(path, "DROP TRIGGER reject")
    result = world.invoke("--apply", input="y\n")
    assert result.exit_code == 0, result.output
    assert world.ledger.counts() == {"retry": 2}
    for sid in world.ids:
        derived = world.derived(sid)
        assert (derived["spinner"], derived["pipeline"], derived["projection"]) == (
            [],
            [],
            None,
        )


def test_llm_estimate_counts_correction_calls_for_long_or_unknown_scripts(world):
    first, second = world.ids
    spinner = world.state / "spinner.sqlite3"
    ((raw,),) = query(spinner, "SELECT parsed FROM results WHERE source_id=?", first)
    parsed = json.loads(raw) | {"text": "가" * 30001, "segments": []}
    query(
        spinner,
        "UPDATE results SET parsed=? WHERE source_id=?",
        json.dumps(parsed),
        first,
    )
    query(spinner, "DELETE FROM results WHERE source_id=?", second)
    result = world.invoke()
    assert "review documents: 3..4 " in result.output, result.output


def test_damaged_spinner_cache_is_deleted_not_an_obstacle(world):
    query(
        world.state / "spinner.sqlite3",
        "UPDATE results SET parsed='not json' WHERE source_id=?",
        world.ids[0],
    )
    result = world.invoke("--apply", input="y\n")
    assert result.exit_code == 0, result.output
    assert "review documents: 2..3 " in result.output
    assert world.ledger.counts() == {"retry": 2}


@pytest.mark.parametrize(
    "database, sql, label, option",
    [
        (
            "summary",
            "INSERT INTO packages VALUES ('pkg', 1, 'not json', 'script')",
            "package",
            "--allow-unreadable-packages",
        ),
        (
            "fabric",
            "INSERT INTO threads(thread_id, payload) VALUES ('thr', 'not json')",
            "Fabric",
            "--allow-unreadable-threads",
        ),
    ],
)
def test_unreadable_protection_rows_refuse_apply(world, database, sql, label, option):
    query(world.state / f"{database}.sqlite3", sql)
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
    assert world.ledger.counts() == {"retry": 2}


def test_preview_explains_each_excluded_source_id(world):
    first, second = world.ids
    query(
        world.state / "fabric.sqlite3",
        "INSERT INTO threads(thread_id, payload) VALUES ('thr', ?)",
        json.dumps({"source_id": first}),
    )
    result = world.invoke("--source-id", first, "--source-id", "src_typo")
    assert result.exit_code == 0, result.output
    assert f"Excluded {first}: has a Fabric Thread" in result.output
    assert "Excluded src_typo: no runtime record" in result.output


def test_apply_replans_after_acquiring_the_lock(world, monkeypatch):
    first = world.ids[0]
    acquire = InstanceLock.__enter__

    def change_then_acquire(lock):
        # The server finishes a Source just before it stops.
        world.ledger.record(first, "done")
        return acquire(lock)

    monkeypatch.setattr(InstanceLock, "__enter__", change_then_acquire)
    before = world.derived(first)["spinner"]
    result = world.invoke("--apply", input="y\n")
    assert result.exit_code == 0, result.output
    assert "Eligible Sources: 1 " in result.output
    assert world.derived(first)["spinner"] == before


def test_rebuilt_card_is_newer_than_the_one_the_phone_keeps(database, world):
    first = world.ids[0]
    pipeline = world.state / "pipeline.sqlite3"
    projection = world.projections / f"{first}.json"
    set_revision = (
        "UPDATE items SET payload=json_set(payload, '$.revision', ?) WHERE source_id=?"
    )
    query(pipeline, set_revision, 7, first)
    kept = json.loads(projection.read_text()) | {"revision": 7}
    assert world.invoke("--apply", "--limit", "1", input="y\n").exit_code == 0
    tick(database, world.config, FakeLlm())
    rebuilt = json.loads(projection.read_text())
    # PipelineStore.merge accepts only a higher revision of the same capture.
    assert rebuilt["status"] == "review"
    assert rebuilt["revision"] > kept["revision"]
    assert rebuilt["capture_id"] == kept["capture_id"]


def test_revision_floor_never_goes_down_when_applied_again(world):
    first = world.ids[0]
    pipeline = world.state / "pipeline.sqlite3"
    floor = "SELECT revision FROM revision_floors WHERE source_id=?"
    for revision, expected in ((9, 9), (2, 9), (12, 12)):
        query(
            pipeline,
            "INSERT OR REPLACE INTO items VALUES (?, ?)",
            first,
            json.dumps({"revision": revision}),
        )
        world.ledger.record(first, "failed", error_class="RateLimited")
        result = world.invoke("--apply", "--source-id", first, input="y\n")
        assert result.exit_code == 0, result.output
        assert query(pipeline, floor, first) == [(expected,)]
