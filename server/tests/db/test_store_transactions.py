"""Ported stores run alone or inside a Unit of Work, and keep SQLite's write order.

A store built from a ``Database`` commits each call on its own. Built from a
``UnitOfWork`` it commits or rolls back with it and uses its clock. Writers of one store
are serialized until commit, so the phone feed never exposes a newer sequence
number while an older one is still uncommitted.
"""

import threading

import pytest

from weaver.action import ActionOutbox
from weaver.mobile.store import FeedItem, MobileStore


def item(resource_id):
    return FeedItem(0, "review", resource_id, 1, "upsert", "digest", None)


def test_store_writes_inside_a_unit_of_work_roll_back_with_it(database):
    with pytest.raises(RuntimeError), database.uow() as uow:
        ActionOutbox(uow).initialize(7)
        raise RuntimeError("later step failed")
    assert ActionOutbox(database).baseline() is None

    with database.uow() as uow:
        ActionOutbox(uow).initialize(7)
    assert ActionOutbox(database).baseline() == 7


def test_store_inside_a_unit_of_work_writes_the_unit_of_work_time(database, db_clock):
    with database.uow() as uow:
        MobileStore(uow).create_device("fold", "n1", frozenset({"read"}))
    (device,) = MobileStore(database).devices()
    assert device.created_at == "2026-11-30T00:00:00.000000+00:00"
    assert db_clock() == database.clock()


def test_feed_sequence_becomes_visible_in_commit_order(database):
    store = MobileStore(database)
    started, done = threading.Event(), threading.Event()

    def second_writer():
        started.set()
        store.feed_record([item("pkg_b")])
        done.set()

    with database.uow() as uow:
        MobileStore(uow).feed_record([item("pkg_a")])
        thread = threading.Thread(target=second_writer)
        thread.start()
        started.wait(5)
        assert not done.wait(0.3)  # waits for the open feed transaction
        assert store.feed_page(0, 10) == ([], False)
    thread.join(5)

    items, _ = store.feed_page(0, 10)
    assert [entry.resource_id for entry in items] == ["pkg_a", "pkg_b"]
    assert items[0].seq < items[1].seq


@pytest.fixture
def impatient(database_url, db_clock):
    """The same database with a store lock timeout of a fraction of a second."""
    from weaver.db.database import Database

    with Database(database_url, clock=db_clock, lock_timeout=0.2) as db:
        yield db


def test_a_writer_gives_up_on_a_held_store_lock_and_returns_its_connection(
    database, impatient
):
    from weaver.db.store import StoreBusy

    with database.uow() as uow:
        ActionOutbox(uow).initialize(7)  # holds the action_outbox lock
        for _ in range(impatient.pool.max_size + 1):
            with pytest.raises(StoreBusy):
                ActionOutbox(impatient).initialize(8)
        # Every failed writer gave its connection back: readers still answer.
        assert ActionOutbox(impatient).baseline() is None
    ActionOutbox(impatient).initialize(8)
    assert ActionOutbox(impatient).baseline() == 7


def test_a_busy_lock_inside_a_unit_of_work_restores_nothing_it_did_not_set(
    database, impatient
):
    from weaver.db.store import StoreBusy

    with database.uow() as holder:
        ActionOutbox(holder).initialize(7)
        with impatient.uow() as uow:
            with pytest.raises(StoreBusy):
                ActionOutbox(uow).initialize(8)
            row = uow.conn.execute("SHOW lock_timeout").fetchone()
            assert row["lock_timeout"] == "0"
            MobileStore(uow).create_device("fold", "n1", frozenset({"read"}))
    assert [d.label for d in MobileStore(database).devices()] == ["fold"]
