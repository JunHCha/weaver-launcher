"""`weaver db import-sqlite` moves the old per-file SQLite state once, losslessly.

After the import the stores read what the old server had: the Fabric log and
its epoch, the dictionary and its LLM lineage, review history, Actions, phone
pairing and feed cursor, alerts, LLM caps, Spinner results, Wiki baselines and
compiler state, the archive index and reference search. Phones keep their
cursor and never see a reused feed seq; finished Sources are not processed
again; the first Wiki scan confirms no human edit. Unsafe states are refused
before anything is written, any difference rolls everything back, a dry run
leaves nothing behind, and the old files are never modified.
"""

import fcntl
import json
import os
from datetime import UTC, datetime
from types import SimpleNamespace

import psycopg
import pytest
import typer
from psycopg.rows import dict_row
from typer.testing import CliRunner

from weaver.action.outbox import ActionOutbox
from weaver.alert.history import AlertHistory
from weaver.app import cli
from weaver.archive.store import ArchiveIndex
from weaver.context import ContextDictionary
from weaver.db.cli import open_database
from weaver.db.database import Database
from weaver.db.importer import import_sqlite, target_tables
from weaver.fabric.store import FabricStore
from weaver.llm.ledger import Ledger
from weaver.loom.summary_state import SummaryJournal
from weaver.mobile.store import FeedItem, MobileStore
from weaver.reference.index import find_references
from weaver.runtime.ledger import RuntimeLedger
from weaver.runtime.progress import PipelineJournal
from weaver.schema import Source
from weaver.spinner.pipeline import SpinnerResults
from weaver.spinner.webex import WebexProvenanceStore
from weaver.wiki.compiler import CompilerState
from weaver.wiki.store import WikiPages, WikiStore

from .legacy_sqlite import (
    PAGE_BYTES,
    PAGE_MTIME,
    SHARE_SOURCE,
    WEBEX_SOURCE,
    LegacyServer,
    digest,
)

NOW = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)


@pytest.fixture
def legacy(tmp_path):
    return LegacyServer(tmp_path).build()


def run(database_url, legacy, **options):
    lines: list[str] = []
    code = import_sqlite(
        database_url,
        legacy.state,
        legacy.archive,
        echo=lines.append,
        clock=lambda: NOW,
        **options,
    )
    return code, "\n".join(lines)


def written_rows(database_url):
    """Rows in every import target plus import markers (pre-seeded rows aside)."""
    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        counts = {
            table: conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]
            for table in [*target_tables(), "legacy_import"]
        }
    counts.pop("mobile_meta")
    return {table: n for table, n in counts.items() if n}


# --- the journey ---------------------------------------------------------------


def test_cli_imports_every_area_and_leaves_the_old_files_untouched(
    database_url, legacy
):
    before = {path: digest(path) for path in legacy.files()}
    result = CliRunner().invoke(
        cli, ["db", "import-sqlite", "--config", str(legacy.config(database_url))]
    )
    assert result.exit_code == 0, result.output
    assert "Imported and verified; committed." in result.output
    assert "mobile.sqlite3:feed -> mobile_feed: 2 / 2" in result.output
    assert (
        "runtime.sqlite3:sources -> runtime_source: 3 / 2 (1 skipped" in result.output
    )
    assert "1 payload file(s) missing (rowid 2)" in result.output
    assert {path: digest(path) for path in legacy.files()} == before
    assert database_url.split("@")[-1] not in result.output


def test_fabric_log_and_epoch_are_the_old_ones(database, database_url, legacy):
    assert run(database_url, legacy)[0] == 0
    fabric = FabricStore(database)
    assert fabric.payloads() == [(1, '{"n":1}'), (2, '{"n":2}'), (3, '{"n":3}')]
    assert fabric.head() == 3
    assert fabric.epoch() == "fab_legacy"


def test_phone_pairing_and_feed_cursor_stay_valid(database, database_url, legacy):
    assert run(database_url, legacy)[0] == 0
    mobile = MobileStore(database)
    assert (mobile.server_id, mobile.feed_epoch) == ("srv_legacy", "ep_legacy")
    assert mobile.device_for_token("token-1").device_id == "dev_1"
    assert mobile.checkpoint("dev_1") == ("ep_legacy", 5)
    assert mobile.operation("op_legacy").status == "succeeded"
    items, more = mobile.feed_page(after=3, limit=10)
    assert [item.seq for item in items] == [5] and not more
    mobile.feed_record([FeedItem(0, "review", "pkg_new", 1, "upsert", "d3", "{}")])
    # The old sqlite_sequence was 436: seqs a phone may have seen stay unused.
    assert mobile.feed_head() == 437


def test_llm_caps_and_records_continue(database, database_url, legacy):
    assert run(database_url, legacy)[0] == 0
    ledger = Ledger(database)
    assert [record["task"] for record in ledger.records()] == ["summary", "wiki"]
    assert ledger.records()[0]["cost"] == 0.1
    assert ledger.policy_backlog() == [
        (WEBEX_SOURCE, "2026-11-30T01:02:03.456789+00:00")
    ]
    assert ledger.take_daily_call("2026-11-30", 18) is True
    assert ledger.take_daily_call("2026-11-30", 18) is False
    assert ledger.wiki_available("2026-11-30", 4) is False


def test_review_history_actions_alerts_and_spinner_are_kept(
    database, database_url, legacy
):
    assert run(database_url, legacy)[0] == 0
    journal = SummaryJournal(database)
    assert [row_id for row_id, _ in journal.package_rows()] == [1, 2]
    assert journal.latest_revision("pkg_2") == 1
    assert journal.source_time("pkg_1") == ("2026-11-30T09:00:00+09:00", False)
    assert journal.contact("pkg_1") == "홍길동"
    outbox = ActionOutbox(database)
    assert (outbox.cursor(), outbox.baseline()) == (3, 1)
    [action, *_meta] = outbox.fingerprint_rows()
    assert action[0] == "act_1" and 1764500000.25 in action
    alerts = AlertHistory(database)
    assert alerts.issued("alr_1") and alerts.basis("alr_2") == "due"
    assert alerts.delivery_ids() == (["alr_1"], ["alr_2"])
    attempts = [
        row for row in SpinnerResults(database).fingerprint_rows() if len(row) == 8
    ]
    assert attempts == [(7, SHARE_SOURCE, "v1", 1, "parse", "done", None, 0.1)]
    provenance = WebexProvenanceStore(database).get(WEBEX_SOURCE)
    assert provenance.space_id == "space_1" and provenance.day == "2026-11-30"
    assert [m.segment_id for m in provenance.messages] == ["s1"]


def test_wiki_state_and_reference_search_are_kept(database, database_url, legacy):
    assert run(database_url, legacy)[0] == 0
    pages = WikiPages(database)
    [page] = pages.rows()
    assert (page.content, page.mtime) == (PAGE_BYTES, PAGE_MTIME)
    assert pages.binding() == (str(legacy.vault.resolve()), "Weaver")
    assert (
        pages.delivered("rev_2") is False
        and pages.has_edit("pages/project.md") is False
    )
    assert CompilerState(database, "wiki-compiler").bookmark() == 12
    assert CompilerState(database, "wiki-documents").bookmark() == 5
    [hit] = find_references(database, [], "펌웨어 업데이트")
    assert hit.path == "notes/router.md"
    assert ArchiveIndex(database).source_ids() == [SHARE_SOURCE, WEBEX_SOURCE]


def test_first_wiki_scan_after_import_confirms_no_human_edit(
    database, database_url, legacy
):
    page = legacy.vault / "Weaver" / "pages" / "project.md"
    page.parent.mkdir(parents=True)
    page.write_bytes(PAGE_BYTES)
    os.utime(page, ns=(0, 1_764_500_000_123_456_789))
    (legacy.state / "wiki.sqlite3").unlink()
    legacy.write(
        "wiki.sqlite3",
        {
            "pages": [
                {
                    "path": "pages/project.md",
                    "content": PAGE_BYTES,
                    "rev": "0" * 40,
                    "readonly": 0,
                    "mtime": page.stat().st_mtime,
                }
            ],
            "binding": [{"vault": str(legacy.vault.resolve()), "folder": "Weaver"}],
        },
    )
    assert run(database_url, legacy)[0] == 0
    store = WikiStore(
        database, legacy.vault, legacy.state, clock=lambda: NOW.timestamp()
    )
    assert store.scan(NOW.timestamp() + 86_400) == []
    [row] = WikiPages(database).rows()
    assert row.candidate is None and row.content == PAGE_BYTES


def test_finished_sources_stay_finished_and_progress_revisions_continue(
    database, database_url, legacy
):
    assert run(database_url, legacy)[0] == 0
    assert RuntimeLedger(database).final_ids() == {"src_done", "src_failed"}
    journal = PipelineJournal(database, publish_files=False)
    source = Source.model_validate_json(ArchiveIndex(database).source_rows()[0][1])
    assert source.source_id == SHARE_SOURCE
    # The old live item was at revision 4 (its floor said 2): phones keep it.
    assert journal.receive(source, NOW).revision == 5


@pytest.mark.parametrize(("webex", "unknown"), [(True, True), (False, False)])
def test_entries_without_origin_follow_the_old_backfill(
    database, database_url, tmp_path, webex, unknown
):
    legacy = LegacyServer(tmp_path, webex=webex).build()
    code, output = run(database_url, legacy)
    assert code == 0, output
    dictionary = ContextDictionary(database, archive=ArchiveIndex(database))
    ids, any_unknown = dictionary.policy_origins()
    # "zeta" kept its proven non-Webex lineage; "alpha" had no origin row and
    # is judged as the old constructor did: unknown only if Webex exists.
    assert ids == {SHARE_SOURCE}
    assert any_unknown is unknown
    assert [e.name for e in dictionary.snapshot().list_entries()] == [
        "Alpha",
        "Zeta",
        "회사",
    ]


def test_older_files_get_the_old_upgrade_defaults(database, database_url, legacy):
    """Columns and tables that older releases added on upgrade."""
    for name in ("summary.sqlite3", "index.sqlite3", "llm.sqlite3"):
        (legacy.state / name).unlink(missing_ok=True)
        (legacy.archive / name).unlink(missing_ok=True)
    legacy.write(
        "summary.sqlite3",
        {"source_times": [{"id": "pkg_1", "occurred_at": "2026-11-30T09:00:00+09:00"}]},
        schema="CREATE TABLE source_times (id TEXT PRIMARY KEY, occurred_at TEXT NOT NULL);",
    )
    legacy.write(
        "index.sqlite3",
        {
            "captures": [
                {
                    "seq": 1,
                    "capture_id": "cap_1",
                    "source_id": SHARE_SOURCE,
                    "sha256": "c" * 64,
                    "manifest_json": "{}",
                    "receipt_json": "{}",
                }
            ],
            "sources": [
                {
                    "source_id": SHARE_SOURCE,
                    "sha256": "c" * 64,
                    "payload_ref": "payloads/cc/x.txt",
                    "source_json": "not json",
                }
            ],
        },
        schema=(
            "CREATE TABLE sources (source_id TEXT PRIMARY KEY, sha256 TEXT NOT NULL"
            " UNIQUE, payload_ref TEXT NOT NULL, source_json TEXT NOT NULL);"
            "CREATE TABLE captures (seq INTEGER PRIMARY KEY, capture_id TEXT NOT NULL"
            " UNIQUE, source_id TEXT NOT NULL, sha256 TEXT NOT NULL, manifest_json"
            " TEXT NOT NULL, receipt_json TEXT NOT NULL);"
        ),
        user_version=1,
    )
    started = "2026-11-29T23:30:00+00:00"
    legacy.write(
        "llm.sqlite3",
        {
            "llm_calls": [
                {
                    "id": f"c{n}",
                    "month": "2026-11",
                    "charged_nano": 0,
                    "record": json.dumps(
                        {
                            "status": "timeout",
                            "backend": "codex_cli",
                            "attempts": 1,
                            "started_at": started,
                        }
                    ),
                }
                for n in range(3)
            ]
        },
        schema=(
            "CREATE TABLE llm_calls (id TEXT PRIMARY KEY, month TEXT NOT NULL,"
            " charged_nano INTEGER NOT NULL, record TEXT NOT NULL);"
        ),
    )
    code, output = run(database_url, legacy)
    assert code == 0, output
    assert SummaryJournal(database).source_time("pkg_1") == (
        "2026-11-30T09:00:00+09:00",
        True,
    )
    with database.connection() as conn:
        capture = conn.execute("SELECT capture_host FROM archive_capture").fetchone()
        timeouts = conn.execute(
            "SELECT day, calls FROM llm_ledger_cli_timeout"
        ).fetchall()
    assert capture["capture_host"] is None
    # An unreadable Source may be from Webex: the policy check stays closed.
    assert ArchiveIndex(database).has_webex_source() is True
    local_day = datetime.fromisoformat(started).astimezone().date().isoformat()
    assert [(row["day"], row["calls"]) for row in timeouts] == [(local_day, 3)]
    assert "cli_timeouts absent" in output


def test_refuses_an_unexpected_schema_version(database_url, legacy):
    (legacy.state / "context.sqlite3").unlink()
    legacy.write("context.sqlite3", user_version=1)
    assert_refused(database_url, legacy, "context.sqlite3: user_version 1, expected 2")


# --- what the report says -------------------------------------------------------


def test_text_nul_is_cleaned_and_counted(database, database_url, legacy):
    path = legacy.state / "summary.sqlite3"
    path.unlink()
    legacy.write(
        "summary.sqlite3",
        {"contacts": [{"id": "pkg_1", "name": "홍\x00길동"}]},
    )
    code, output = run(database_url, legacy)
    assert code == 0, output
    assert "summary.sqlite3:contacts: 1 NUL/non-finite value(s) replaced" in output
    assert SummaryJournal(database).contact("pkg_1") == "홍�길동"
    assert "홍" not in output


def test_report_names_times_whose_spelling_changes(database, database_url, legacy):
    (legacy.state / "runtime.sqlite3").unlink()
    legacy.write(
        "runtime.sqlite3",
        {
            "sources": [
                {
                    "source_id": "src_done",
                    "status": "done",
                    "updated_at": "2026-11-01T09:00:00+09:00",
                }
            ]
        },
    )
    code, output = run(database_url, legacy)
    assert code == 0, output
    assert (
        "runtime.sqlite3:sources.updated_at: 1 time(s) will read back in canonical"
        " UTC spelling" in output
    )
    [(source_id, status, _, updated)] = RuntimeLedger(database).statuses()
    assert (source_id, status, updated) == (
        "src_done",
        "done",
        "2026-11-01T00:00:00+00:00",
    )


# --- refusals: nothing is written --------------------------------------------------


def assert_refused(database_url, legacy, needle):
    before = {path: digest(path) for path in legacy.files()}
    code, output = run(database_url, legacy)
    assert code == 1
    assert needle in output
    assert written_rows(database_url) == {}
    assert {path: digest(path) for path in legacy.files()} == before
    return output


def test_refuses_a_file_left_with_a_journal(database_url, legacy):
    (legacy.state / "mobile.sqlite3-wal").write_bytes(b"")
    assert_refused(database_url, legacy, "mobile.sqlite3-wal exists")


def test_refuses_while_the_server_runs(database_url, legacy):
    fd = os.open(legacy.state / "weaver.lock", os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert_refused(database_url, legacy, "stop it before importing")
    finally:
        os.close(fd)


def test_refuses_when_postgresql_already_has_data(database, database_url, legacy):
    ActionOutbox(database).initialize(9)
    before = written_rows(database_url)
    code, output = run(database_url, legacy)
    assert code == 1 and "action_meta already has rows" in output
    assert written_rows(database_url) == before


def test_refuses_a_second_import(database, database_url, legacy):
    assert run(database_url, legacy)[0] == 0
    before = written_rows(database_url)
    code, output = run(database_url, legacy)
    assert code == 1 and "already has imported areas" in output
    assert written_rows(database_url) == before


def test_refuses_an_unfinished_reextract_plan(database_url, legacy):
    (legacy.state / "reextract.sqlite3").unlink()
    legacy.write(
        "reextract.sqlite3", {"plans": [{"key": "k", "payload": "{}", "done": 0}]}
    )
    assert_refused(database_url, legacy, "reextract --discard-plan --yes")


def test_refuses_a_fabric_log_without_epoch(database_url, legacy):
    (legacy.state / "fabric.sqlite3").unlink()
    legacy.write(
        "fabric.sqlite3", {"threads": [{"seq": 1, "thread_id": "t", "payload": "{}"}]}
    )
    assert_refused(database_url, legacy, "fabric_meta: no epoch")


def test_refuses_a_review_stage_the_new_schema_rejects(database_url, legacy):
    (legacy.state / "summary.sqlite3").unlink()
    legacy.write(
        "summary.sqlite3",
        {
            "reviews": [
                {
                    "id": "p",
                    "revision": 1,
                    "verdict": "{}",
                    "prepared": "{}",
                    "stage": "APPLYING",
                }
            ]
        },
    )
    output = assert_refused(
        database_url, legacy, "summary.sqlite3:reviews rowid=1: stage is outside"
    )
    assert "APPLYING" not in output


# --- rollback, dry run and the start guard --------------------------------------


def test_a_verification_difference_rolls_everything_back(database_url, legacy):
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(
            "CREATE FUNCTION corrupt() RETURNS trigger LANGUAGE plpgsql AS"
            " $$ BEGIN NEW.name := NEW.name || '!'; RETURN NEW; END $$"
        )
        conn.execute(
            "CREATE TRIGGER corrupt BEFORE INSERT ON summary_contact"
            " FOR EACH ROW EXECUTE FUNCTION corrupt()"
        )
    output = assert_refused(database_url, legacy, "summary_contact: rowid=1 differs")
    assert "rolled back" in output


def test_dry_run_verifies_and_writes_nothing(database_url, legacy):
    before = {path: digest(path) for path in legacy.files()}
    code, output = run(database_url, legacy, dry_run=True)
    assert code == 0 and "Dry run" in output
    assert written_rows(database_url) == {}
    assert {path: digest(path) for path in legacy.files()} == before


def test_server_start_guard_passes_only_after_import(database_url, legacy):
    settings = SimpleNamespace(
        database=SimpleNamespace(url=database_url),
        state_root=legacy.state,
        archive_root=legacy.archive,
    )
    with pytest.raises(typer.Exit), open_database(settings):
        pytest.fail("unimported state must not open")
    assert run(database_url, legacy)[0] == 0
    with open_database(settings) as database:
        assert isinstance(database, Database)
