"""SourceStore contract: storage, dedup, conflicts and receipts.

Bodies are content-addressed files that are durable before the PostgreSQL
index names them; the index never points at bytes that are not there. Each
capture gets one Receipt, recorded with its index row and returned unchanged
on every retry.
"""

import errno
import json
import os
import stat
import threading

import pytest

from weaver.archive import (
    ArchiveIntegrityError,
    CaptureConflict,
    PayloadMismatch,
    SourceNotFound,
)
from weaver.archive import store as store_module
from weaver.schema import Receipt, Source

from .conftest import AUDIO, CAP, CAP2, CAP3, TEXT, manifest, staged_file


def receipt_of(store, capture_id) -> Receipt:
    stored = store.stored_capture(capture_id)
    assert stored is not None
    return stored[1]


def is_new(store, capture_id) -> bool:
    return store.stored_capture(capture_id) is None


def all_files(root):
    return sorted(
        p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()
    )


def payload_files(dirs):
    return [p for p in all_files(dirs["archive"]) if p.startswith("payloads/")]


# ---- new commit / get --------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "ext", "kind", "channel"),
    [
        (TEXT, "txt", "text", "share_text"),
        (TEXT, "txt", "text", "kakao"),
        (AUDIO, "m4a", "fleece", "call"),
        (AUDIO, "m4a", "fleece", "voice_memo"),
    ],
)
def test_new_capture_is_archived_indexed_and_receipted(
    store, dirs, body, ext, kind, channel
):
    m = manifest(body=body, ext=ext, kind=kind, channel=channel)
    source = store.commit(m, staged_file(dirs["staging"], m, body))

    assert source.source_id.startswith("src_")
    assert (source.capture_id, source.kind, source.channel) == (CAP, kind, channel)
    assert source.sha256 == m.sha256 and source.hints == m.hints
    assert source.payload_ref == f"payloads/{m.sha256[:2]}/{m.sha256}.{ext}"
    archived = dirs["archive"] / source.payload_ref
    assert archived.read_bytes() == body
    assert stat.S_IMODE(archived.stat().st_mode) == 0o600

    receipt = receipt_of(store, CAP)
    assert (receipt.capture_id, receipt.source_id, receipt.sha256) == (
        CAP,
        source.source_id,
        m.sha256,
    )
    assert json.loads(receipt.model_dump_json()).keys() == {
        "schema_version",
        "capture_id",
        "source_id",
        "sha256",
        "received_at",
    }
    assert store.get(source.source_id) == source
    assert store.source_for_capture(CAP) == source.source_id


def test_get_unknown_source_raises(store):
    with pytest.raises(SourceNotFound):
        store.get("src_01ARZ3NDEKTSV4RRFFQ69G5FA0")
    with pytest.raises(SourceNotFound):
        store.locate("src_01ARZ3NDEKTSV4RRFFQ69G5FA0")
    with pytest.raises(SourceNotFound):
        store.captures_for("src_01ARZ3NDEKTSV4RRFFQ69G5FA0")
    assert store.source_for_capture(CAP) is None


def test_get_reads_archive_after_the_staged_copy_is_removed(open_store, dirs):
    m = manifest()
    payload = staged_file(dirs["staging"], m, TEXT)
    source = open_store().commit(m, payload)
    payload.unlink()  # staging is released once the archive holds the body

    restarted = open_store()
    assert restarted.get(source.source_id) == source
    located = restarted.locate(source.source_id)
    assert located.source == source
    assert located.payload_path.read_bytes() == TEXT
    assert located.payload_path.is_relative_to(dirs["archive"])


# ---- duplicates and conflicts ------------------------------------------------


def test_same_capture_resent_reuses_source_and_receipt(store, dirs):
    m = manifest()
    first = store.commit(m, staged_file(dirs["staging"], m, TEXT))
    receipt = receipt_of(store, CAP)
    again = store.commit(m, staged_file(dirs["staging"], m, TEXT))
    assert again == first
    assert receipt_of(store, CAP) == receipt
    assert len(payload_files(dirs)) == 1


def test_different_capture_same_hash_links_existing_source(store, dirs):
    m1 = manifest(CAP, channel="share_text", hints={"counterpart": None})
    m2 = manifest(
        CAP2,
        channel="kakao",
        hints={"counterpart": "합성 상대"},
        occurred_at="2026-11-07T15:20:00+09:00",
    )
    first = store.commit(m1, staged_file(dirs["staging"], m1, TEXT))
    assert is_new(store, CAP2)
    second = store.commit(m2, staged_file(dirs["staging"], m2, TEXT))

    # Source is fixed to the first manifest; no new Source or payload.
    assert second == first and second.channel == "share_text"
    assert len(store.sources()) == 1 and len(payload_files(dirs)) == 1
    assert receipt_of(store, CAP2).source_id == first.source_id
    assert receipt_of(store, CAP2).capture_id == CAP2
    assert store.source_for_capture(CAP2) == first.source_id
    # Every manifest is preserved verbatim, in arrival order.
    records = store.captures_for(first.source_id)
    assert [r.manifest for r in records] == [m1, m2]
    assert [r.receipt.capture_id for r in records] == [CAP, CAP2]


def test_same_capture_different_hash_is_conflict(store, dirs):
    m = manifest()
    source = store.commit(m, staged_file(dirs["staging"], m, TEXT))
    archived_before = all_files(dirs["archive"])
    receipt = receipt_of(store, CAP)

    other = b"different synthetic body"
    changed = manifest(body=other)
    with pytest.raises(CaptureConflict):
        store.commit(changed, staged_file(dirs["staging"], changed, other))

    assert receipt_of(store, CAP) == receipt
    assert (dirs["archive"] / source.payload_ref).read_bytes() == TEXT
    assert payload_files(dirs) == [
        p for p in archived_before if p.startswith("payloads/")
    ]
    assert store.get(source.source_id) == source
    assert len(store.sources()) == 1


def test_restart_resolves_every_capture_without_duplicates(open_store, dirs):
    m1, m2 = manifest(CAP), manifest(CAP2)
    m3 = manifest(CAP3, body=AUDIO, ext="m4a", kind="fleece", channel="call")
    first = open_store()
    s1 = first.commit(m1, staged_file(dirs["staging"], m1, TEXT))
    first.commit(m2, staged_file(dirs["staging"], m2, TEXT))
    s3 = first.commit(m3, staged_file(dirs["staging"], m3, AUDIO))

    restarted = open_store()
    assert {c: restarted.source_for_capture(c) for c in (CAP, CAP2, CAP3)} == {
        CAP: s1.source_id,
        CAP2: s1.source_id,
        CAP3: s3.source_id,
    }
    for m, body in ((m1, TEXT), (m2, TEXT), (m3, AUDIO)):
        restarted.commit(m, staged_file(dirs["staging"], m, body))
    assert [s.source_id for s in restarted.sources()] == [s1.source_id, s3.source_id]
    assert len(payload_files(dirs)) == 2


def test_concurrent_commits_converge_to_one_source(open_store, dirs):
    manifests = [manifest(CAP), manifest(CAP), manifest(CAP2), manifest(CAP3)] * 4
    barrier = threading.Barrier(len(manifests))
    results, errors = [], []

    def worker(m):
        try:
            # Separate instances share only the files, as separate processes do.
            store = open_store()
            barrier.wait()
            results.append(store.commit(m, dirs["staging"] / f"{CAP}.txt"))
        except Exception as error:  # pragma: no cover - reported below
            errors.append(error)

    (dirs["staging"] / f"{CAP}.txt").write_bytes(TEXT)
    threads = [threading.Thread(target=worker, args=(m,)) for m in manifests]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len({r.source_id for r in results}) == 1
    store = open_store()
    assert len(store.sources()) == 1 and len(payload_files(dirs)) == 1
    assert len(store.captures_for(results[0].source_id)) == 3
    assert {receipt_of(store, c).source_id for c in (CAP, CAP2, CAP3)} == {
        results[0].source_id
    }


# ---- failures leave no Receipt ---------------------------------------------


def test_disk_full_during_copy_leaves_no_trace(store, dirs, monkeypatch):
    existing = manifest(CAP2, body=AUDIO, ext="m4a", kind="fleece")
    kept = store.commit(existing, staged_file(dirs["staging"], existing, AUDIO))
    before = all_files(dirs["archive"])

    def full(fd, chunk):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(store_module, "_write_chunk", full)
    m = manifest()
    with pytest.raises(OSError):
        store.commit(m, staged_file(dirs["staging"], m, TEXT))

    assert payload_files(dirs) == [p for p in before if p.startswith("payloads/")]
    assert is_new(store, CAP)
    assert store.get(kept.source_id) == kept
    assert (dirs["archive"] / kept.payload_ref).read_bytes() == AUDIO

    monkeypatch.undo()
    assert store.commit(m, dirs["staging"] / m.payload).capture_id == CAP


def test_unreadable_payload_leaves_no_trace(store, dirs):
    m = manifest()
    with pytest.raises(OSError):
        store.commit(m, dirs["staging"] / m.payload)  # body never arrived
    assert payload_files(dirs) == [] and is_new(store, CAP)


@pytest.mark.parametrize(
    "body",
    [TEXT[:-1] + b"!", TEXT[:-3], TEXT + b"extra"],
    ids=["hash", "short", "long"],
)
def test_payload_changed_after_verification_is_rejected(store, dirs, body):
    m = manifest()
    with pytest.raises(PayloadMismatch):
        store.commit(m, staged_file(dirs["staging"], m, body))
    assert payload_files(dirs) == [] and is_new(store, CAP)


def test_symlinked_payload_is_not_followed(store, dirs, tmp_path):
    m = manifest()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(TEXT)
    os.symlink(outside, dirs["staging"] / m.payload)
    with pytest.raises(PayloadMismatch):
        store.commit(m, dirs["staging"] / m.payload)
    assert is_new(store, CAP)


def test_foreign_file_at_archive_path_is_never_overwritten(store, dirs):
    m = manifest()
    final = dirs["archive"] / "payloads" / m.sha256[:2] / f"{m.sha256}.txt"
    final.parent.mkdir(parents=True)
    final.write_bytes(b"corrupt")
    with pytest.raises(ArchiveIntegrityError):
        store.commit(m, staged_file(dirs["staging"], m, TEXT))
    assert final.read_bytes() == b"corrupt"
    assert is_new(store, CAP)


# ---- interrupted stages recover on retry ------------------------------------


class Crash(BaseException):
    """Simulated power loss: not an Exception, so nothing may swallow it."""


def crash_after(monkeypatch, store, name):
    original = getattr(store, name)

    def wrapper(*args, **kwargs):
        original(*args, **kwargs)
        raise Crash()

    monkeypatch.setattr(store, name, wrapper)


def test_crash_after_payload_before_index_recovers(open_store, dirs, monkeypatch):
    m = manifest()
    payload = staged_file(dirs["staging"], m, TEXT)
    store = open_store()
    crash_after(monkeypatch, store, "_store_payload")
    with pytest.raises(Crash):
        store.commit(m, payload)
    assert len(payload_files(dirs)) == 1  # orphan body, but no index, no receipt
    assert is_new(store, CAP)

    retried = open_store()
    source = retried.commit(m, payload)
    assert len(payload_files(dirs)) == 1
    assert receipt_of(retried, CAP).source_id == source.source_id


def test_crash_after_the_index_commit_returns_the_same_receipt(
    open_store, dirs, monkeypatch
):
    m = manifest()
    store = open_store()
    crash_after(monkeypatch, store, "_index_capture")
    with pytest.raises(Crash):
        store.commit(m, staged_file(dirs["staging"], m, TEXT))
    receipt = receipt_of(store, CAP)

    retried = open_store()
    source = retried.commit(m, dirs["staging"] / m.payload)
    assert receipt_of(retried, CAP) == receipt
    assert receipt.source_id == source.source_id
    assert len(retried.sources()) == 1


def test_stale_archive_temporaries_are_swept(open_store, dirs):
    m = manifest()
    directory = dirs["archive"] / "payloads" / m.sha256[:2]
    directory.mkdir(parents=True)
    stale = directory / f".{m.sha256}.0123456789abcdef.tmp"
    fresh = directory / f".{m.sha256}.fedcba9876543210.tmp"
    foreign = directory / "keep.me"
    for path in (stale, fresh, foreign):
        path.write_bytes(b"x")
    os.utime(stale, (0, 0))
    open_store()
    assert not stale.exists() and fresh.exists() and foreign.exists()


def test_payload_directories_are_private(store, dirs):
    m = manifest()
    store.commit(m, staged_file(dirs["staging"], m, TEXT))
    payloads = dirs["archive"] / "payloads"
    for directory in (payloads, next(payloads.iterdir())):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_source_json_matches_shared_schema(store, dirs):
    from jsonschema import Draft202012Validator, FormatChecker

    from .conftest import ROOT

    m = manifest()
    source = store.commit(m, staged_file(dirs["staging"], m, TEXT))
    for name, model in (("Source", source), ("Receipt", receipt_of(store, CAP))):
        schema = json.loads((ROOT / "schema" / f"{name}.schema.json").read_text())
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(
            json.loads(model.model_dump_json())
        )
    assert isinstance(source, Source)


# ---- PR #44 review regressions ----------------------------------------------


def record_fsyncs(monkeypatch):
    calls = []
    real = store_module._fsync_directory

    def recording(directory):
        calls.append(directory)
        real(directory)

    monkeypatch.setattr(store_module, "_fsync_directory", recording)
    return calls


def test_reused_payload_directory_is_fsynced_before_index(
    open_store, dirs, monkeypatch
):
    """Crash after link but before the directory fsync: the retry must make
    the entry durable before committing the index and publishing a receipt."""
    m = manifest()
    final = dirs["archive"] / "payloads" / m.sha256[:2] / f"{m.sha256}.txt"
    final.parent.mkdir(parents=True)
    final.write_bytes(TEXT)
    store = open_store()
    calls = record_fsyncs(monkeypatch)
    original = store._index_capture

    def index(*args):
        assert final.parent in calls and final.parent.parent in calls
        return original(*args)

    monkeypatch.setattr(store, "_index_capture", index)
    store.commit(m, staged_file(dirs["staging"], m, TEXT))


def test_existing_shard_directory_still_fsyncs_parent(store, dirs, monkeypatch):
    m = manifest()
    (dirs["archive"] / "payloads" / m.sha256[:2]).mkdir(parents=True)
    calls = record_fsyncs(monkeypatch)
    store.commit(m, staged_file(dirs["staging"], m, TEXT))
    shard = dirs["archive"] / "payloads" / m.sha256[:2]
    assert shard in calls and shard.parent in calls


def test_payload_body_uses_full_fsync(store, dirs, monkeypatch):
    synced = []
    real = store_module.full_fsync
    monkeypatch.setattr(
        store_module, "full_fsync", lambda fd: (synced.append(fd), real(fd))
    )
    m = manifest()
    store.commit(m, staged_file(dirs["staging"], m, TEXT))
    assert synced


def test_private_mode_is_corrected_on_every_start(open_store, dirs):
    store = open_store()
    m = manifest()
    store.commit(m, staged_file(dirs["staging"], m, TEXT))
    os.chmod(dirs["archive"], 0o755)
    open_store()
    assert stat.S_IMODE(dirs["archive"].stat().st_mode) == 0o700


def test_indexed_source_whose_body_is_missing_is_refused(store, dirs):
    m = manifest()
    source = store.commit(m, staged_file(dirs["staging"], m, TEXT))
    (dirs["archive"] / source.payload_ref).unlink()
    other = manifest(CAP2)

    with pytest.raises(ArchiveIntegrityError):
        store.commit(other, staged_file(dirs["staging"], other, TEXT))

    assert is_new(store, CAP2)


def test_index_is_shared_by_every_store_over_the_same_database(
    open_store, dirs, database
):
    m = manifest()
    source = open_store().commit(m, staged_file(dirs["staging"], m, TEXT))
    reader = store_module.ArchiveIndex(database)
    assert reader.get(source.source_id) == source
    assert reader.source_for_capture(CAP) == source.source_id
    assert reader.source_ids() == [source.source_id]


def test_capture_hosts_are_preserved_per_capture_and_after_restart(open_store, dirs):
    store = open_store()
    first = manifest(capture_host="phone")
    second = manifest(capture_id=CAP2, capture_host="mac")
    third = manifest(capture_id=CAP3)
    source = store.commit(first, staged_file(dirs["staging"], first, TEXT))
    for item in (second, third):
        assert store.commit(item, staged_file(dirs["staging"], item, TEXT)) == source
    assert [c.capture_host for c in open_store().captures_for(source.source_id)] == [
        "phone",
        "mac",
        None,
    ]


def test_progress_recovers_all_distinct_capture_hosts(
    open_store, dirs, tmp_path, database
):
    from weaver.runtime.progress import PipelineJournal, PipelinePublisher

    store = open_store()
    first = manifest(capture_host="phone")
    source = store.commit(first, staged_file(dirs["staging"], first, TEXT))
    journal = PipelineJournal(database)
    publisher = PipelinePublisher(journal, store, None, None)
    assert publisher.receive(source).capture_hosts == ["phone"]
    for item in (
        manifest(capture_id=CAP2, capture_host="mac"),
        manifest(capture_id=CAP3),
    ):
        store.commit(item, staged_file(dirs["staging"], item, TEXT))
    publisher = PipelinePublisher(journal, open_store(), None, None)
    assert publisher.receive(source).capture_hosts == ["mac", "phone", "unknown"]
    assert journal.get(source.source_id).capture_hosts == ["mac", "phone", "unknown"]


def test_a_retried_commit_keeps_the_original_journal_after_staging_is_gone(
    dirs, database
):
    archive = store_module.ArchiveStore(database, dirs["archive"])
    m = manifest()
    payload = staged_file(dirs["staging"], m, TEXT)
    source = archive.commit(m, payload)
    first = archive.stored_capture(CAP)
    payload.unlink()
    restarted = store_module.ArchiveStore(database, dirs["archive"])
    assert restarted.commit(m, payload) == source
    assert restarted.stored_capture(CAP) == first
