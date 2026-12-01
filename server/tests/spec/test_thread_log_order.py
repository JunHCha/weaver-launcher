"""A reader that bookmarks the last Thread seq it saw never misses a Thread.

Fabric issues ``seq`` while it holds its write lock until commit, so seqs have
no gaps and a lower seq is never committed after a higher one: a writer that
arrives during a slow commit waits and takes the next seq, a rolled-back batch
leaves no hole, and a reader following ``after_seq`` sees every Thread exactly
once, in seq order, however writers interleave (ADR-033).
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest

from weaver.db.database import allow_nested_uow
from weaver.fabric import FabricStore, ThreadConflict, ThreadQuery
from weaver.schema import ThreadDraft


def draft(key: str, **changes: object) -> ThreadDraft:
    data: dict[str, object] = dict(
        thread_id=key,
        kind="기록",
        content="기록",
        occurred_at=datetime(2025, 1, 1, tzinfo=UTC),
        recorded_at=datetime(2025, 1, 2, tzinfo=UTC),
        tags=["홍길동"],
        field=None,
        value=None,
        source_id="src_01ARZ3NDEKTSV4RRFFQ69G5FAV",
        actor="human",
        direction=None,
        resolves=None,
        retracts=None,
        correction=None,
    )
    data.update(changes)
    return ThreadDraft.model_validate(data)


def visible(database) -> list[int]:
    return sorted(
        t.seq
        for t in FabricStore(database).entries(ThreadQuery(include_executions=True))
    )


def wait_for_lock_waiter(database) -> None:
    """Until some session waits on an advisory lock (the second writer)."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with database.connection() as conn:
            row = conn.execute(
                "SELECT count(*) AS n FROM pg_locks"
                " WHERE locktype = 'advisory' AND NOT granted"
            ).fetchone()
        if row["n"]:
            return
        time.sleep(0.01)
    raise AssertionError("the second writer never waited for the Fabric lock")


def test_a_writer_arriving_during_a_slow_commit_waits_and_takes_the_next_seq(
    database,
):
    with ThreadPoolExecutor(max_workers=1) as pool:
        with database.uow() as uow:
            slow = FabricStore(uow).append([draft("slow")])
            later = pool.submit(FabricStore(database).append, [draft("later")])
            with allow_nested_uow():  # observed from outside the open unit
                wait_for_lock_waiter(database)
                # Neither is visible while the first commit is pending: the
                # later writer cannot show a higher seq ahead of the
                # uncommitted one.
                assert visible(database) == []
            assert not later.done()
        assert visible(database) in ([1], [1, 2])
        assert later.result(timeout=10)[0].seq == 2
    assert slow[0].seq == 1
    assert visible(database) == [1, 2]


def test_a_rolled_back_batch_leaves_no_gap(database):
    store = FabricStore(database)
    store.append([draft("a")])
    with pytest.raises(RuntimeError), database.uow() as uow:
        FabricStore(uow).append([draft("discarded")])
        raise RuntimeError("abort")
    with pytest.raises(ThreadConflict):
        store.append([draft("b"), draft("a", content="다름")])
    assert store.append([draft("c")])[0].seq == 2
    assert visible(database) == [1, 2]


def test_a_bookmarking_reader_sees_every_thread_once_in_order(database):
    writers, per_writer = 3, 15
    total = writers * per_writer
    done = threading.Event()
    seen: list[int] = []
    gaps: list[tuple[int, list[int]]] = []

    def write(writer: int) -> None:
        store = FabricStore(database)
        for n in range(per_writer):
            store.append([draft(f"w{writer}-{n}")])

    def follow() -> None:
        store = FabricStore(database)
        bookmark = 0
        while True:
            finished = done.is_set()
            rows = store.entries(ThreadQuery(after_seq=bookmark))
            seqs = sorted(t.seq for t in rows)
            if seqs != list(range(bookmark + 1, bookmark + 1 + len(seqs))):
                gaps.append((bookmark, seqs))
            seen.extend(seqs)
            bookmark = max(seqs, default=bookmark)
            if finished:
                return

    reader = threading.Thread(target=follow)
    reader.start()
    try:
        with ThreadPoolExecutor(max_workers=writers) as pool:
            list(pool.map(write, range(writers)))
    finally:
        done.set()
        reader.join(timeout=30)
    assert gaps == []
    assert seen == list(range(1, total + 1))
