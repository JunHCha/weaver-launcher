"""Runtime integration of review, summary lookup, schedules and alerts.

Captures arrive committed in the archive and verdicts and Action results
journaled, as the phone API leaves them; the resident loop turns them into
reviews, Fabric facts, Actions and alerts. Nothing in a leftover shared folder
of the removed files transport is read or changed.
"""

import threading
from pathlib import Path

import pytest
from server.tests.fake_responses import edit_response, fixture_response
from server.tests.harness.loop import (
    capture,
    decide,
    manifest,
    open_packages,
    operation_state,
    report,
    start,
    step,
    write_config,
)

from weaver.config import load_config
from weaver.llm.policy import LlmPolicy
from weaver.runtime.assemble import Plugins, build_runtime


class _AnyOrigin:
    def resolve(self, source_id):
        return ("call", None)


def open_policy():
    """Real gate over synthetic Source IDs that never reach an archive."""
    return LlmPolicy(
        _AnyOrigin(), shared_sources=lambda: (), webex_present=lambda: False
    )


@pytest.mark.parametrize(
    ("count", "batch_calls", "bad_item", "save_failure"),
    [
        (5, 1, False, False),
        (5, 1, True, False),
        (5, 1, False, True),
        (37, 8, False, False),
    ],
)
def test_batch_backlog_creates_one_review_per_source(
    database, tmp_path, count, batch_calls, bad_item, save_failure, monkeypatch
):
    import json

    class BatchLlm(FakeLlm):
        def __init__(self):
            self.tasks = []

        def generate_json(self, task, system, user, schema):
            self.tasks.append(task)
            if task == "loom.summary":
                return schema.model_validate(
                    {"script": "정리", "body": "요약", "questions": []}
                )
            assert task == "loom.summary_batch"
            sources = json.loads(user)["sources"]
            items = [
                {
                    "source_id": source["source_id"],
                    "evidence_quote": source["source_text"],
                    "script": source["script"],
                    "body": "요약",
                    "questions": [],
                    "segments": [],
                }
                for source in sources
            ]
            if bad_item:
                items[0]["evidence_quote"] = "다른 원문의 근거 문장입니다"
            return schema.model_validate({"items": items})

    config = write_config(tmp_path, '[llm]\nbackend = "claude_cli"\n')
    llm = BatchLlm()
    runtime = build_runtime(
        config, database=database, plugins=Plugins(client=llm, policy=open_policy())
    )
    if save_failure:
        drafts = runtime.processor.drafts
        save = drafts.save_response
        pending = [True]

        def fail_once(*args, **kwargs):
            if pending.pop() if pending else False:
                raise OSError("synthetic")
            return save(*args, **kwargs)

        monkeypatch.setattr(drafts, "save_response", fail_once)
    for i in range(count):
        cap = "cap_" + str(i).zfill(26)
        data = f"합성 원문의 구별 가능한 내용 번호 {i:03d}입니다".encode()
        received = manifest(cap, data, hints={"counterpart": "홍길동"})
        capture(config, database, received, data)
    runtime._tick(threading.Event())
    packages = open_packages(config, database)
    assert llm.tasks == ["loom.summary_batch"] * batch_calls + (
        ["loom.summary"] if bad_item or save_failure else []
    )
    assert len(packages) == count
    assert len({package.source_id for package in packages}) == count
    assert {package.source_text for package in packages} == {
        f"합성 원문의 구별 가능한 내용 번호 {i:03d}입니다" for i in range(count)
    }
    assert len(runtime.ledger.batch_fallback_ids()) == int(bad_item or save_failure)


class FakeLlm:
    model = "fake"

    def generate_json(self, task, system, user, schema):
        if task == "loom.summary":
            return fixture_response(
                schema, {"script": "원문", "body": "요약", "questions": []}
            )
        if task == "loom.approve":
            return fixture_response(
                schema, {"body": "요약", "corrections": [], "threads": []}
            )
        raise AssertionError(task)

    def generate_text(self, task, system, user):
        raise AssertionError(task)


def test_runtime_processes_a_capture_without_any_shared_folder(database, tmp_path):
    from weaver.runtime.progress import PipelineJournal

    config = write_config(tmp_path)
    plugins = Plugins(client=FakeLlm(), policy=open_policy())
    runtime = start(config, database, plugins)
    assert [task.name for task in runtime.maintenance] == ["actions", "mobile"]
    data = b"synthetic text"
    source = capture(
        config, database, manifest("cap_01ARZ3NDEKTSV4RRFFQ69G5FAV", data), data
    )
    step(runtime)
    assert len(open_packages(config, database)) == 1
    item = PipelineJournal(database).get(source.source_id)
    assert item.location == "user" and item.status == "review"
    # A restart recovers the same journal without a second review.
    step(start(config, database, plugins))
    assert len(open_packages(config, database)) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "archive",
        "log",
        "server.toml",
        "state",
        "vault",
    ]


def test_leftover_files_of_the_removed_files_transport_are_left_alone(
    database, tmp_path
):
    """An old config still names sync_root; its folders are neither read nor changed."""
    config_file = tmp_path / "server.toml"
    config_file.write_text(
        "\n".join(
            f'{key}_root = "{key}"'
            for key in ("sync", "archive", "vault", "state", "log")
        )
        + '\n[mobile]\nbind = "127.0.0.1"\n'
    )
    config = load_config(config_file, init_directories=True)
    data = b"synthetic text"
    left = manifest("cap_01ARZ3NDEKTSV4RRFFQ69G5FAV", data)
    sync = tmp_path / "sync"
    files = {
        sync / "outbox" / left.payload: data,
        sync / "outbox" / f"{left.capture_id}.json": left.model_dump_json().encode(),
        sync / "receipts" / "cap_old.json": b"{}",
        sync / "proposals" / "pkg_old.r1.json": b"{}",
        sync / "proposals" / "pipeline" / "src_old.json": b"{}",
        sync / "decisions" / "pkg_old.r1.json": b"{}",
        sync / "actions" / ("act_" + "0" * 32 + ".json"): b"{}",
        sync / "action-results" / ("act_" + "0" * 32 + ".json"): b"{}",
    }
    for path, body in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    runtime = start(config, database, Plugins(client=FakeLlm(), policy=open_policy()))
    step(runtime)
    step(runtime)
    assert {p: p.read_bytes() for p in sync.rglob("*") if p.is_file()} == files
    assert runtime.feed.sources() == []
    assert open_packages(config, database) == []


def test_capture_approval_and_restart(database, tmp_path):
    from weaver.fabric import FabricStore, ThreadQuery

    config = write_config(tmp_path)
    plugins = Plugins(client=FakeLlm(), policy=open_policy())
    runtime = start(config, database, plugins)
    data = b"test text"
    received = manifest(
        "cap_01ARZ3NDEKTSV4RRFFQ69G5FAV", data, hints={"counterpart": "홍길동"}
    )
    capture(config, database, received, data)
    step(runtime)
    (package,) = open_packages(config, database)
    operation = decide(config, database, package)
    runtime = start(config, database, plugins)
    step(runtime)
    assert operation_state(database, operation) == "applied"
    assert open_packages(config, database) == []
    assert len(list((config.archive_root / "summaries").glob("*/*.json"))) == 1
    assert FabricStore(database).entries(ThreadQuery()) == []


def test_review_budget_gate_stops_repeat_calls(database, tmp_path):
    from weaver.llm.errors import BudgetExceeded

    class BudgetClient(FakeLlm):
        calls = 0
        exhausted = True

        def generate_json(self, task, system, user, schema):
            if task == "loom.approve":
                self.calls += 1
                if self.exhausted:
                    raise BudgetExceeded()
            return super().generate_json(task, system, user, schema)

    config = write_config(tmp_path)
    client = BudgetClient()
    runtime = start(config, database, Plugins(client=client, policy=open_policy()))
    package, _ = runtime.processor.drafts.create(
        "src_01ARZ3NDEKTSV4RRFFQ69G5FAV", "원문"
    )
    operation = decide(config, database, package)
    step(runtime, 10)
    assert not runtime.gate.available and client.calls == 1
    for _ in range(10):  # within the gate's one-minute recheck
        step(runtime, 5.5)
    assert client.calls == 1 and operation_state(database, operation) != "applied"
    client.exhausted = False
    step(runtime, 61)
    assert client.calls == 2 and operation_state(database, operation) == "applied"


def test_a_replacement_review_replaces_the_earlier_summary(database, tmp_path):
    from weaver.schema import EventSummary

    config = write_config(tmp_path)
    plugins = Plugins(client=FakeLlm(), policy=open_policy())
    runtime = start(config, database, plugins)
    data = b"test text"
    capture(config, database, manifest("cap_01ARZ3NDEKTSV4RRFFQ69G5FAV", data), data)
    step(runtime)
    (first,) = open_packages(config, database)
    decide(config, database, first)
    step(runtime)
    summaries = list((config.archive_root / "summaries").glob("*/*.json"))
    original = EventSummary.model_validate_json(summaries[0].read_bytes())
    second, _ = runtime.processor.drafts.create(first.source_id, "수정된 원문")
    decide(config, database, second)
    runtime = start(config, database, plugins)
    step(runtime)
    summaries = [
        EventSummary.model_validate_json(p.read_bytes())
        for p in (config.archive_root / "summaries").glob("*/*.json")
    ]
    assert len(summaries) == 2
    replacement = next(
        item for item in summaries if item.summary_id != original.summary_id
    )
    assert replacement.replaces == original.summary_id
    assert open_packages(config, database) == []
    step(runtime)
    assert len(list((config.archive_root / "summaries").glob("*/*.json"))) == 2


def test_wiki_configuration_and_runtime_wiring(database, tmp_path):
    config = write_config(
        tmp_path,
        '\n[wiki]\nenabled = true\nfolder = "Notes/Wiki"\ntimezone = "UTC"\nsettle_seconds = 0\ninterval_seconds = 1\n',
    )
    runtime = build_runtime(
        config,
        database=database,
        plugins=Plugins(client=FakeLlm(), policy=open_policy()),
    )
    assert config.wiki.enabled
    assert config.wiki.timezone == "UTC"
    assert any(task.name == "wiki" for task in runtime.maintenance)
    runtime._tick(threading.Event())
    assert (config.vault_root / "Notes/Wiki/열린 요청.md").exists()


def test_capture_to_wiki_and_human_feedback(database, tmp_path, monkeypatch):
    import json
    import os
    import time
    from datetime import UTC, datetime

    from weaver.fabric import FabricStore, ThreadQuery

    now = [time.time()]

    class ClockDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(now[0], tz or UTC)

    monkeypatch.setattr("weaver.wiki.compiler.datetime", ClockDatetime)

    class WikiFake(FakeLlm):
        def __init__(self):
            self.compile_inputs = []

        def generate_json(self, task, system, user, schema):
            if task == "loom.approve":
                return fixture_response(
                    schema,
                    {
                        "body": "요약",
                        "new_entries": [{"name": "홍길동", "kind": "person"}],
                        "corrections": [],
                        "threads": [
                            {
                                "kind": "요청",
                                "content": "검토 요청",
                                "occurred_at": "2026-01-01T00:00:00Z",
                                "tags": ["홍길동"],
                                "field": None,
                                "value": None,
                                "direction": "받음",
                                "resolves": None,
                                "retracts": None,
                            }
                        ],
                    },
                )
            if task == "wiki.compile_batch":
                payload = json.loads(user)
                self.compile_inputs.append(payload)
                previous = "\n".join(p["body"] for p in payload["existing_pages"])
                return fixture_response(
                    schema,
                    {
                        "pages": [
                            {
                                "title": "홍길동",
                                "role": "person",
                                "summary": "홍길동 관련 업무",
                                "thread_ids": [
                                    t["thread_id"] for t in payload["threads"]
                                ],
                                "state_tag": None,
                                "aliases": [],
                                "body": "# 홍길동\n\n위키 본문\n"
                                + (
                                    "사람의 수정\n" if "사람의 수정" in previous else ""
                                ),
                            }
                        ],
                        "excluded_threads": [],
                        "digests": [
                            {
                                "path": target["path"],
                                "sentences": [
                                    {"text": "요약", "evidence": target["evidence"]}
                                ],
                            }
                            for target in payload["digest_targets"]
                        ],
                    },
                )
            if task == "wiki.human_edit":
                return edit_response(
                    schema,
                    user,
                    {"changes": [{"content": "사람의 수정", "tags": ["홍길동"]}]},
                )
            return super().generate_json(task, system, user, schema)

        def generate_text(self, task, system, user):
            assert task == "wiki.compile"
            payload = json.loads(user)
            self.compile_inputs.append(payload)
            return payload["page"] or "위키 본문"

    config = write_config(tmp_path, "\n[wiki]\nenabled = true\ninterval_seconds = 1\n")
    client = WikiFake()
    plugins = Plugins(client=client, policy=open_policy())
    runtime = start(config, database, plugins)
    data = b"test text"
    received = manifest(
        "cap_01ARZ3NDEKTSV4RRFFQ69G5FAV", data, hints={"counterpart": "홍길동"}
    )
    capture(config, database, received, data)
    step(runtime)
    (package,) = open_packages(config, database)
    operation = decide(config, database, package)
    runtime = start(config, database, plugins)
    step(runtime)  # the verdict is applied after this pass's Wiki task...
    assert operation_state(database, operation) == "applied"
    step(runtime)  # ...which copies its summary on the next pass
    assert len(list((config.archive_root / "summaries").glob("*/*.json"))) == 1
    fabric = FabricStore(database)
    assert len(fabric.entries(ThreadQuery())) == 1
    root = config.vault_root / "Weaver"
    copy = next((root / "summaries").glob("*.md"))
    assert "요약" in copy.read_text()
    job = next(task.run.__self__ for task in runtime.maintenance if task.name == "wiki")
    job.store.clock = lambda: now[0]
    # Setup can take more than a second under the full suite. Start the quiet
    # period at the actual latest write, rather than the pre-setup frozen clock.
    now[0] = max(now[0], *(p.stat().st_mtime for p in root.rglob("*.md"))) + 1801
    job.run()
    assert copy.stem in (root / "열린 요청.md").read_text()
    assert list((root / "Digest").rglob("*.md"))
    page = root / "pages/홍길동.md"
    page.write_text(page.read_text().replace("위키 본문", "위키 본문\n사람의 수정"))
    job.run()
    assert len(fabric.entries(ThreadQuery())) == 1
    assert "사람의 수정" in page.read_text()
    os.utime(page, (now[0], now[0]))
    now[0] += 1801
    job.run()
    threads = fabric.entries(ThreadQuery())
    assert len(threads) == 2 and threads[-1].actor == "human"
    assert "사람의 수정" in client.compile_inputs[-1]["existing_pages"][0]["body"]
    assert "사람의 수정" in page.read_text()
    now[0] += 1801
    job.run()
    assert len(fabric.entries(ThreadQuery())) == 2


def test_wiki_config_rejects_invalid_values(tmp_path):
    import pytest

    from weaver.config import ConfigError

    config_file = tmp_path / "server.toml"
    roots = "\n".join(
        f'{key}_root = "{key}"' for key in ("archive", "vault", "state", "log")
    )
    config_file.write_text(roots)
    assert not load_config(config_file, init_directories=True).wiki.enabled
    for value in (
        "enabled = 1",
        'folder = "../escape"',
        'timezone = "invalid"',
        "settle_seconds = -1",
        "interval_seconds = 0",
        'vault_root = "state"',
    ):
        config_file.write_text(roots + "\n[wiki]\n" + value)
        with pytest.raises(ConfigError):
            load_config(config_file, init_directories=True)


def test_runtime_turns_approved_schedules_into_actions_and_records_results(
    database, tmp_path
):
    import json
    from datetime import UTC, datetime

    from weaver.action import ActionDispatch, ActionOutbox
    from weaver.fabric import FabricStore, ThreadQuery
    from weaver.schema import ActionResult, ThreadDraft

    class ScheduleLlm(FakeLlm):
        def generate_json(self, task, system, user, schema):
            if task == "loom.approve":
                assert json.loads(user)["timezone"] == "America/New_York"
                base = {
                    "occurred_at": "2026-01-01T00:00:00Z",
                    "tags": [],
                    "resolves": None,
                    "retracts": None,
                }
                return fixture_response(
                    schema,
                    {
                        "body": "요약",
                        "new_entries": [{"name": "홍길동", "kind": "person"}],
                        "corrections": [],
                        "threads": [
                            base
                            | {
                                "kind": "요청",
                                "content": "준비",
                                "field": None,
                                "value": None,
                                "direction": "받음",
                            },
                            base
                            | {
                                "kind": "일정",
                                "content": "회의",
                                "field": "schedule",
                                "value": {
                                    "start": "2026-01-02T09:00:00",
                                    "end": None,
                                    "timezone": None,
                                },
                                "direction": None,
                                "blocked_by_index": 0,
                            },
                        ],
                    },
                )
            return super().generate_json(task, system, user, schema)

    config = write_config(tmp_path, '\n[time]\ntimezone = "America/New_York"\n')
    plugins = Plugins(client=ScheduleLlm(), policy=open_policy())
    runtime = start(config, database, plugins)
    dispatch = ActionDispatch(ActionOutbox(database), FabricStore(database))
    package, _ = runtime.processor.drafts.create(
        "src_01ARZ3NDEKTSV4RRFFQ69G5FAV",
        "원문",
        source_occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    decide(config, database, package)
    step(runtime)  # the verdict is applied at the end of the pass
    step(runtime)
    fabric = FabricStore(database)
    request, schedule = fabric.entries(ThreadQuery())
    # Blocked by an open request: nothing is offered to the phone.
    assert dispatch.dispatchable() == []
    now = datetime.now(UTC)
    fabric.append(
        [
            ThreadDraft(
                thread_id="decision",
                kind="결정",
                content="완료",
                occurred_at=now,
                recorded_at=now,
                tags=[],
                field=None,
                value=None,
                source_id=package.source_id,
                actor="human",
                direction=None,
                resolves=request.thread_id,
                retracts=None,
                correction=None,
            )
        ]
    )
    step(runtime)
    (action,) = dispatch.dispatchable()
    assert (action.kind, action.thread_id, action.seq) == (
        "calendar.register",
        schedule.thread_id,
        schedule.seq,
    )
    assert action.payload.title == "회의"
    assert action.payload.timezone == "America/New_York"
    # The phone's result becomes a 실행 Thread; a restart replays it harmlessly.
    result = ActionResult(
        schema_version=2,
        action_id=action.action_id,
        outcome="completed",
        external_id="content://calendar/events/7",
        attempts=1,
        finished_at=now,
        error=None,
    )
    operation = report(database, result)
    runtime = start(config, database, plugins)
    step(runtime)
    assert operation_state(database, operation) == "applied"
    (recorded,) = fabric.entries(ThreadQuery(kind="실행"))
    assert recorded.executes == schedule.thread_id and recorded.actor == "system"
    assert dispatch.dispatchable() == []
    assert report(database, result) == operation  # resent after a lost response
    step(runtime)
    assert len(fabric.entries(ThreadQuery(kind="실행"))) == 1
    withdrawal_time = datetime.now(UTC)
    fabric.append(
        [
            ThreadDraft(
                thread_id="withdrawal",
                kind="기록",
                content="취소",
                occurred_at=withdrawal_time,
                recorded_at=withdrawal_time,
                tags=[],
                field=None,
                value=None,
                source_id=package.source_id,
                actor="human",
                direction=None,
                resolves=None,
                retracts=schedule.thread_id,
                correction=None,
            )
        ]
    )
    step(runtime)
    (remove,) = dispatch.dispatchable()
    assert remove.kind == "calendar.remove"
    assert remove.external_id == "content://calendar/events/7"


def test_runtime_alerts_when_a_new_approval_moves_an_approved_schedule(
    database, tmp_path
):
    import json
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from jsonschema import Draft202012Validator, FormatChecker

    from weaver.alert import AlertHistory, ScheduleAlertDetector
    from weaver.schema import Alert

    class MovingLlm(FakeLlm):
        start = "2026-01-02T09:00:00"

        def generate_json(self, task, system, user, schema):
            if task != "loom.approve":
                return super().generate_json(task, system, user, schema)
            return fixture_response(
                schema,
                {
                    "body": "요약",
                    "new_entries": [{"name": "홍길동", "kind": "person"}],
                    "corrections": [],
                    "threads": [
                        {
                            "kind": "일정",
                            "content": "주간 회의",
                            "occurred_at": "2026-01-01T00:00:00Z",
                            "tags": ["홍길동"],
                            "field": "schedule",
                            "value": {
                                "start": self.start,
                                "end": None,
                                "timezone": "Asia/Seoul",
                            },
                            "direction": None,
                            "resolves": None,
                            "retracts": None,
                        }
                    ],
                },
            )

    config = write_config(tmp_path)
    llm = MovingLlm()
    runtime = start(config, database, Plugins(client=llm, policy=open_policy()))
    zone = ZoneInfo("Asia/Seoul")
    detector = ScheduleAlertDetector(
        AlertHistory(database),
        timezone=zone,
        clock=lambda: datetime(2026, 1, 1, 12, 0, tzinfo=zone),
    )
    runtime.publisher.alerts = (detector, runtime.publisher.alerts[1])

    def approve(source, start):
        llm.start = start
        package, _ = runtime.processor.drafts.create(
            source,
            "원문",
            source_occurred_at=datetime(2026, 1, 1, tzinfo=ZoneInfo("UTC")),
        )
        decide(config, database, package)
        step(runtime)  # the verdict is applied at the end of the pass...
        step(runtime)  # ...and the next pass detects the moved schedule
        return package

    def alerts():
        return AlertHistory(database).bodies(device_id="phone")

    approve("src_01ARZ3NDEKTSV4RRFFQ69G5FAV", "2026-01-02T09:00:00")
    assert alerts() == []
    package = approve("src_01ARZ3NDEKTSV4RRFFQ69G5FAW", "2026-01-02T11:00:00")
    [alert] = alerts()
    payload = json.loads(alert.model_dump_json())
    schema = json.loads(
        (
            Path(__file__).resolve().parents[2] / "schema" / "Alert.schema.json"
        ).read_text()
    )
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(payload)
    assert Alert.model_validate(payload).package_id == package.package_id
    assert "주간 회의" not in payload["message"] and "홍길동" not in payload["message"]
    assert AlertHistory(database).bodies(pending=True) == []  # delivered
    # Later passes do not issue it again.
    step(runtime)
    assert alerts() == [alert]


def test_wiki_refuses_unignored_git_vault(database, tmp_path):
    import subprocess

    from typer.testing import CliRunner

    from weaver.app import cli
    from weaver.wiki.home import VaultNotIgnored

    config = write_config(
        tmp_path, '\n[wiki]\nenabled = true\nfolder = "Weaver"\ntimezone = "UTC"\n'
    )
    config_file = config.config_file
    subprocess.run(["git", "init", "-q", str(config.vault_root)], check=True)
    with pytest.raises(VaultNotIgnored):
        build_runtime(
            config,
            database=database,
            plugins=Plugins(client=FakeLlm(), policy=open_policy()),
        )
    assert not (config.vault_root / "Weaver").exists()
    result = CliRunner().invoke(
        cli,
        ["run", "--config", str(config_file)],
        env={"WEAVER_DATABASE_URL": database.url},
    )
    assert result.exit_code == 78
    assert not (config.vault_root / "Weaver").exists()
