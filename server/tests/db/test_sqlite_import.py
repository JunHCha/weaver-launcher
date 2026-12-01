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
from weaver.runtime.progress import PipelineJournal
from weaver.schema import Source
from weaver.spinner.pipeline import SpinnerResults
from weaver.spinner.webex import WebexProvenanceStore
from weaver.tracking.sources import SourceStates
from weaver.wiki.compiler import CompilerState
from weaver.wiki.store import WikiPages, WikiStore

from .legacy_sqlite import (
    PAGE_BYTES,
    PAGE_MTIME,
    PRE_CLI_DAY,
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
        "runtime.sqlite3:sources -> pipeline_stage_run[summarize]: 3 / 2 (1 skipped"
        in result.output
    )
    assert "1 payload file(s) missing (rowid 2)" in result.output
    # Files-transport state has rows but is left behind on purpose.
    assert "not imported: mobile.sqlite3:transports - files transport removed" in (
        result.output
    )
    assert "not imported: summary.sqlite3:pending_projections" in result.output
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
    code, output = run(database_url, legacy)
    assert code == 0, output
    ledger = Ledger(database)
    calls = [r for r in ledger.records() if not r["task"].startswith("legacy.")]
    assert [record["task"] for record in calls] == [
        "summary",
        "wiki",
        "loom.summary",
        "loom.summary",
    ]
    assert calls[0]["cost"] == 0.1
    assert calls[2]["usage"] == [{"input_tokens": 1200, "output_tokens": 30}]
    # The totals the old server reported, read through the new Ledger.
    assert ledger.month_total("2026-10") == 1_500_000_000
    assert ledger.month_total("2026-11") == 250_000_000
    assert ledger.daily_calls("2026-11-30") == 17
    assert ledger.daily_calls(PRE_CLI_DAY) == 1
    assert ledger.daily_timeouts("2026-11-30") == 2
    # The counters' differences from the calls are matched and reported.
    assert "1 CLI call(s) recorded before cli_day" in output
    assert "cli_timeouts: 1 day(s) differ from the calls; 2 adjustment" in output
    assert "cli_daily: 2 day(s) differ from the calls; 15 adjustment" in output
    assert "not imported: llm.sqlite3:cli_wiki_pauses" in output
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
    assert pages.version()[1] > 0  # phone page-hint cache keys still move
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
    states = SourceStates(database).all()
    assert {sid: s.state for sid, s in states.items()} == {
        "src_done": "done",
        "src_failed": "failed",
    }
    assert states["src_failed"].error_code == "contract"
    journal = PipelineJournal(database)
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
        "Router",
        "Zeta",
        "회사",
    ]
    zeta = dictionary.resolve("Zeta")
    assert zeta.aliases == ("제타",) and zeta.human_edited and zeta.promoted
    assert dictionary.resolve("공유기").name == "Router"
    assert dictionary.dismissed_pairs() == [("alpha", "zeta")]


def test_entries_of_an_unbound_dictionary_count_as_possibly_webex(
    database, database_url, tmp_path
):
    # No archive binding was ever recorded: unknown lineage is not evidence of
    # a non-Webex write, even when the archive has no Webex Source.
    legacy = LegacyServer(tmp_path, webex=False, bound=False).build()
    assert run(database_url, legacy)[0] == 0
    dictionary = ContextDictionary(database, archive=ArchiveIndex(database))
    assert dictionary.policy_origins()[1] is True


def test_a_day_counter_below_its_calls_stops_counting_the_newest(
    database, database_url, legacy
):
    (legacy.state / "llm.sqlite3").unlink()
    record = {
        "task": "loom.summary",
        "backend": "codex_cli",
        "attempts": 1,
        "cli_day": "2026-11-30",
        "started_at": "2026-11-30T01:00:00+00:00",
    }
    legacy.write(
        "llm.sqlite3",
        {
            "llm_calls": [
                {
                    "id": f"c{n}",
                    "month": "2026-11",
                    "charged_nano": 0,
                    "record": json.dumps(record | {"status": status}),
                }
                for n, status in enumerate(("timeout", "succeeded", "succeeded"))
            ],
            "cli_daily": [{"day": "2026-11-30", "calls": 2}],
            "cli_timeouts": [{"day": "2026-11-30", "calls": 1}],
        },
    )

    code, output = run(database_url, legacy)

    assert code == 0, output
    ledger = Ledger(database)
    assert ledger.daily_calls("2026-11-30") == 2
    assert ledger.daily_timeouts("2026-11-30") == 1
    assert [r["status"] for r in ledger.records()] == [
        "timeout",
        "succeeded",
        "succeeded",
    ]
    assert ledger.records()[2]["legacy_import"]["uncounted_cli_day"] == "2026-11-30"
    assert (
        "cli_daily: 1 day(s) differ from the calls; 0 adjustment row(s) added, 1"
        in (output)
    )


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
    assert capture["capture_host"] is None
    # An unreadable Source may be from Webex: the policy check stays closed.
    assert ArchiveIndex(database).has_webex_source() is True
    local_day = datetime.fromisoformat(started).astimezone().date().isoformat()
    assert Ledger(database).daily_timeouts(local_day) == 3
    assert Ledger(database).daily_calls(local_day) == 3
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
    [status] = SourceStates(database).all().values()
    updated = status.updated_at.astimezone(UTC).isoformat()
    assert (status.source_id, status.state, updated) == (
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


def test_refuses_a_review_the_old_server_left_half_applied(database_url, legacy):
    """A PREPARED review must be applied by the old server before the switch."""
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
                    "stage": "PREPARED",
                }
            ]
        },
    )
    assert_refused(
        database_url, legacy, "summary.sqlite3:reviews rowid=1: stage is outside"
    )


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


def database_state(database_url):
    """Everything a dry run could leave behind, including sequences (which
    never roll back) and rows the stores and migrations pre-create."""
    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        sequences = {
            row["name"]: conn.execute(
                f"SELECT last_value, is_called FROM {row['name']}"
            ).fetchone()
            for row in conn.execute(
                "SELECT format('%I.%I', schemaname, sequencename) AS name"
                " FROM pg_sequences"
            ).fetchall()
        }
        return (
            written_rows(database_url),
            sequences,
            conn.execute("SELECT * FROM mobile_meta ORDER BY key").fetchall(),
            conn.execute("SELECT * FROM reference_stats").fetchall(),
            conn.execute("SELECT * FROM context_revision").fetchall(),
        )


def test_dry_run_verifies_and_writes_nothing(database_url, legacy):
    files = {path: digest(path) for path in legacy.files()}
    before = database_state(database_url)
    code, output = run(database_url, legacy, dry_run=True)
    assert code == 0 and "Dry run" in output
    assert database_state(database_url) == before
    assert {path: digest(path) for path in legacy.files()} == files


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


def test_every_mapped_table_is_exercised_by_this_fixture(
    database, database_url, legacy
):
    from weaver.db.import_tables import TABLES

    assert run(database_url, legacy)[0] == 0
    empty = []
    with database.connection() as conn:
        for spec in TABLES:
            scope = spec.fixed.get("scope")
            query = f"SELECT count(*) AS n FROM {spec.new}" + (
                " WHERE scope = %s" if scope else ""
            )
            if not conn.execute(query, (scope,) if scope else ()).fetchone()["n"]:
                empty.append(f"{spec.label} -> {spec.new}")
    assert empty == []


def test_an_approved_thread_reapplied_after_import_keeps_its_seq(
    database, database_url, databases, legacy, tmp_path
):
    from datetime import timedelta

    from weaver.schema import ThreadDraft

    def draft(key: str, day: int) -> ThreadDraft:
        at = datetime(2026, 11, day, tzinfo=UTC)
        return ThreadDraft.model_validate(
            dict(
                thread_id=key,
                kind="기록",
                content="회의 내용 정리",
                occurred_at=at,
                recorded_at=at + timedelta(hours=1),
                tags=["홍길동"],
                field=None,
                value=None,
                source_id=SHARE_SOURCE,
                actor="human",
                direction=None,
                resolves=None,
                retracts=None,
                correction=None,
            )
        )

    drafts = [draft("thr_first", 1), draft("thr_second", 2)]
    # The old server wrote these payloads; the same code writes them today.
    old = FabricStore(databases(tmp_path / "old-server"))
    old.append(drafts)
    (legacy.state / "fabric.sqlite3").unlink()
    legacy.write(
        "fabric.sqlite3",
        {
            "threads": [
                {"seq": seq, "thread_id": t.thread_id, "payload": payload}
                for (seq, payload), t in zip(old.payloads(), drafts, strict=True)
            ],
            "fabric_meta": [{"key": "epoch", "value": "fab_legacy"}],
        },
    )
    assert run(database_url, legacy)[0] == 0
    fabric = FabricStore(database)
    assert [t.seq for t in fabric.append([drafts[1]])] == [2]
    assert fabric.head() == 2


def test_a_wal_mode_file_closed_cleanly_is_imported(database, database_url, legacy):
    (legacy.state / "proposals.sqlite3").unlink()
    legacy.write(
        "proposals.sqlite3",
        {
            "location_proposals": [
                {
                    "fingerprint": "fp",
                    "proposal_id": "prop_wal",
                    "status": "accepted",
                    "updated_at": "2026-11-30T00:00:00+00:00",
                    "payload": "{}",
                }
            ]
        },
        wal=True,
    )
    assert not (legacy.state / "proposals.sqlite3-wal").exists()
    code, output = run(database_url, legacy)
    assert code == 0, output
    with database.connection() as conn:
        row = conn.execute(
            "SELECT proposal_id, status FROM proposal_location"
        ).fetchone()
    assert (row["proposal_id"], row["status"]) == ("prop_wal", "accepted")


def test_refuses_an_archive_root_without_the_old_index(database_url, legacy, tmp_path):
    wrong = tmp_path / "elsewhere"
    wrong.mkdir()
    lines: list[str] = []
    code = import_sqlite(
        database_url, legacy.state, wrong, echo=lines.append, clock=lambda: NOW
    )
    output = "\n".join(lines)
    assert code == 1
    assert "old state is incomplete, missing index.sqlite3" in output
    assert written_rows(database_url) == {}


def test_refuses_a_dictionary_bound_to_another_archive(database_url, legacy, tmp_path):
    other = tmp_path / "other-archive"
    other.mkdir()
    (legacy.archive / "index.sqlite3").rename(other / "index.sqlite3")
    lines: list[str] = []
    code = import_sqlite(
        database_url, legacy.state, other, echo=lines.append, clock=lambda: NOW
    )
    assert code == 1
    assert "bound to another archive than archive_root" in "\n".join(lines)
    assert written_rows(database_url) == {}


@pytest.mark.parametrize(
    "name", ["fabric.sqlite3", "summary.sqlite3", "mobile.sqlite3"]
)
def test_refuses_old_state_missing_a_core_file(database_url, legacy, name):
    (legacy.state / name).unlink()
    output = assert_refused(
        database_url, legacy, f"old state is incomplete, missing {name}"
    )
    assert str(legacy.state / name) in output


def test_refuses_when_no_old_state_is_found(database_url, tmp_path):
    empty = LegacyServer(tmp_path)
    assert_refused(database_url, empty, "no old state found")


def test_refuses_while_an_old_listener_answers(database_url, legacy):
    import socket

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        lines: list[str] = []
        code = import_sqlite(
            database_url,
            legacy.state,
            legacy.archive,
            echo=lines.append,
            probes=[("127.0.0.1", port)],
        )
    assert code == 1
    assert f"listens on port {port}" in "\n".join(lines)
    assert written_rows(database_url) == {}


def test_an_old_process_writing_during_the_import_rolls_it_back(database_url, legacy):
    before = database_state(database_url)
    mobile = legacy.state / "mobile.sqlite3"

    def clock():
        # An old `mobile serve` commits while the import is in its transaction.
        with mobile.open("ab") as file:
            file.write(b"\0")
        return NOW

    lines: list[str] = []
    code = import_sqlite(
        database_url, legacy.state, legacy.archive, echo=lines.append, clock=clock
    )
    assert code == 1
    assert (
        f"old files changed during the import (an old process is running): {mobile}"
        in "\n".join(lines)
    )
    assert database_state(database_url) == before


def test_a_store_level_difference_rolls_everything_back(database_url, legacy):
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(
            "CREATE FUNCTION new_epoch() RETURNS trigger LANGUAGE plpgsql AS"
            " $$ BEGIN NEW.value := 'fab_other'; RETURN NEW; END $$"
        )
        conn.execute(
            "CREATE TRIGGER new_epoch BEFORE INSERT ON fabric_meta"
            " FOR EACH ROW EXECUTE FUNCTION new_epoch()"
        )
    output = assert_refused(database_url, legacy, "Fabric: epoch differs")
    assert "rolled back" in output


def test_refusal_lists_every_rejected_row(database_url, legacy):
    (legacy.state / "summary.sqlite3").unlink()
    legacy.write(
        "summary.sqlite3",
        {
            "reviews": [
                {
                    "id": p,
                    "revision": 1,
                    "verdict": "{}",
                    "prepared": "{}",
                    "stage": stage,
                }
                for p, stage in (("a", "APPLYING"), ("b", "APPLIED"), ("c", "DONE"))
            ]
        },
    )
    output = assert_refused(database_url, legacy, "(2 problem(s))")
    assert "summary.sqlite3:reviews rowid=1: stage is outside" in output
    assert "summary.sqlite3:reviews rowid=3: stage is outside" in output
    assert "rowid=2" not in output


def test_feed_seqs_also_stay_above_the_recorded_feed_floor(
    database, database_url, legacy
):
    mobile_file = legacy.state / "mobile.sqlite3"
    mobile_file.unlink()
    legacy.write(
        "mobile.sqlite3",
        {
            "meta": [
                {"key": "server_id", "value": "srv_legacy"},
                {"key": "feed_epoch", "value": "ep_legacy"},
                {"key": "feed_floor", "value": "900"},
            ]
        },
        sequences={},
    )
    assert run(database_url, legacy)[0] == 0
    mobile = MobileStore(database)
    assert mobile.feed_head() == 900
    mobile.feed_record([FeedItem(0, "review", "pkg_new", 1, "upsert", "d", "{}")])
    assert mobile.feed_head() == 901


def test_a_write_failure_names_the_table_and_row(database_url, legacy):
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(
            "CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql AS"
            " $$ BEGIN IF NEW.alert_id = 'alr_2' THEN RAISE EXCEPTION 'no';"
            " END IF; RETURN NEW; END $$"
        )
        conn.execute(
            "CREATE TRIGGER refuse BEFORE INSERT ON alert_log"
            " FOR EACH ROW EXECUTE FUNCTION refuse()"
        )
    assert_refused(
        database_url,
        legacy,
        "alerts.sqlite3:alert_log -> alert_log rowid=2: write failed (RaiseException)",
    )


def copied_archive(legacy, tmp_path):
    """The archive moved to a rehearsal copy; the dictionary still names the
    original path (which no longer exists, so it cannot have been read)."""
    original = legacy.archive.resolve()
    copy = tmp_path / "rehearsal-archive"
    legacy.archive.rename(copy)
    return str(original), copy


def rehearse(database_url, legacy, archive, **options):
    lines: list[str] = []
    code = import_sqlite(
        database_url,
        legacy.state,
        archive,
        echo=lines.append,
        clock=lambda: NOW,
        **options,
    )
    return code, "\n".join(lines)


def test_a_copied_archive_is_refused_without_the_declaration(
    database_url, legacy, tmp_path
):
    _, copy = copied_archive(legacy, tmp_path)
    code, output = rehearse(database_url, legacy, copy)
    assert code == 1 and "bound to another archive than archive_root" in output
    assert written_rows(database_url) == {}


@pytest.mark.parametrize(("webex", "unknown"), [(True, True), (False, False)])
def test_a_declared_copy_judges_webex_by_the_copied_index(
    database, database_url, tmp_path, webex, unknown
):
    legacy = LegacyServer(tmp_path, webex=webex).build()
    original, copy = copied_archive(legacy, tmp_path)
    code, output = rehearse(
        database_url, legacy, copy, archive_copied_from=original + "/"
    )
    assert code == 0, output
    assert output.splitlines()[0] == (
        f"archive declared a copy of {original}/ (--archive-copied-from, "
        "rehearsal only)"
    )
    dictionary = ContextDictionary(database, archive=ArchiveIndex(database))
    assert dictionary.policy_origins()[1] is unknown


def test_a_declared_copy_of_another_archive_is_refused(database_url, legacy, tmp_path):
    _, copy = copied_archive(legacy, tmp_path)
    code, output = rehearse(
        database_url, legacy, copy, archive_copied_from=str(tmp_path / "other")
    )
    assert code == 1
    assert "bound to another archive than --archive-copied-from" in output
    assert written_rows(database_url) == {}
