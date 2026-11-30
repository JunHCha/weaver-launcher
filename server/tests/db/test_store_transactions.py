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
