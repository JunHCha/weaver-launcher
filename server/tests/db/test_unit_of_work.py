"""One Unit of Work commits domain rows, new jobs and events together or not at all.

A request or worker step writes its domain change, registers the next job and
publishes an event in one transaction. Either everything becomes visible at
once, or (on any exception, including a failing statement) nothing does: no
orphan job runs for a change that was never saved, and no event announces it.

Work that must follow a commit runs only after it: an after-commit step never
runs for a unit that rolled back, and a store-write hook runs inside the unit
(so what it registers commits with the write) only when the unit wrote that
store.

Everything a unit writes goes through its own connection. In tests, opening a
second unit of the same database on the same thread, directly or through a
store built from the database, fails at once: under load that pattern leaves
every pooled connection waiting for another. Other threads, other databases
and explicitly allowed paths are not affected. Server processes log it
instead, once per calling line, so a busy path cannot flood the log.
"""

import logging
import threading

import pytest

from weaver.action import ActionOutbox
from weaver.db.database import NestedUnitOfWork, allow_nested_uow
from weaver.events.outbox import head_seq, read_events


@pytest.fixture
def notes(database):
    """A stand-in domain table, as a store in the next stage would own."""
    with database.connection() as conn:
        conn.execute("CREATE TABLE note (id text PRIMARY KEY, body text NOT NULL)")
    return database


def _observed(database):
    with database.connection() as conn:
        notes = conn.execute("SELECT id, body FROM note ORDER BY id").fetchall()
        jobs = conn.execute("SELECT kind, source_id FROM job ORDER BY id").fetchall()
        events = [(e.seq, e.topic, e.subject_id) for e in read_events(conn, 0)]
        return notes, jobs, events, head_seq(conn)


def _write_everything(uow, note_id: str) -> None:
    uow.conn.execute("INSERT INTO note (id, body) VALUES (%s, 'approved')", (note_id,))
    uow.jobs.enqueue("wiki.compile", lane="wiki", source_id=note_id)
    uow.publish("note.saved", subject_id=note_id, payload={"body": "approved"})


def test_domain_rows_jobs_and_events_commit_together(notes):
    with notes.uow() as uow:
        _write_everything(uow, "n-1")

    assert _observed(notes) == (
        [{"id": "n-1", "body": "approved"}],
        [{"kind": "wiki.compile", "source_id": "n-1"}],
        [(1, "note.saved", "n-1")],
        1,
    )


def test_an_exception_rolls_back_domain_rows_jobs_and_events(notes):
    with pytest.raises(RuntimeError, match="boom"), notes.uow() as uow:
        _write_everything(uow, "n-1")
        raise RuntimeError("boom")

    assert _observed(notes) == ([], [], [], 0)


def test_a_failing_statement_rolls_back_earlier_writes_of_the_unit(notes):
    with notes.uow() as uow:
        uow.conn.execute("INSERT INTO note (id, body) VALUES ('n-1', 'first')")

    with pytest.raises(Exception, match="duplicate key"), notes.uow() as uow:
        uow.jobs.enqueue("wiki.compile", lane="wiki", source_id="n-1")
        uow.publish("note.saved", subject_id="n-1")
        uow.conn.execute("INSERT INTO note (id, body) VALUES ('n-1', 'again')")

    assert _observed(notes) == ([{"id": "n-1", "body": "first"}], [], [], 0)


def test_rolled_back_units_do_not_consume_event_numbers(notes):
    with pytest.raises(RuntimeError), notes.uow() as uow:
        uow.publish("note.saved", subject_id="lost")
        raise RuntimeError("abandon")
    with notes.uow() as uow:
        uow.publish("note.saved", subject_id="kept")

    assert _observed(notes)[2] == [(1, "note.saved", "kept")]


def test_events_of_one_unit_keep_their_publish_order(notes):
    with notes.uow() as uow:
        for name in ("first", "second", "third"):
            uow.publish("note.saved", subject_id=name)

    assert _observed(notes)[2] == [
        (1, "note.saved", "first"),
        (2, "note.saved", "second"),
        (3, "note.saved", "third"),
    ]


def test_a_unit_opened_inside_another_on_the_same_thread_fails(notes):
    with pytest.raises(NestedUnitOfWork), notes.uow() as outer:
        _write_everything(outer, "n-1")
        with notes.uow():
            pytest.fail("the nested unit must not open")

    assert _observed(notes) == ([], [], [], 0)


def test_a_store_built_from_the_database_cannot_write_inside_a_unit(database):
    with pytest.raises(NestedUnitOfWork), database.uow():
        ActionOutbox(database).initialize(7)

    with database.uow() as uow:
        ActionOutbox(uow).initialize(7)  # the unit's own connection
    assert ActionOutbox(database).baseline() == 7


def test_another_thread_opens_its_own_unit_while_one_is_open(notes):
    errors = []

    def other_thread():
        try:
            with notes.uow() as uow:
                _write_everything(uow, "n-2")
        except BaseException as error:
            errors.append(error)

    with notes.uow() as uow:
        _write_everything(uow, "n-1")
        thread = threading.Thread(target=other_thread)
        thread.start()
        thread.join(10)

    assert errors == []
    assert [note["id"] for note in _observed(notes)[0]] == ["n-1", "n-2"]


def test_an_allowed_path_may_open_a_nested_unit(notes):
    with notes.uow() as outer, allow_nested_uow():
        _write_everything(outer, "n-1")
        with notes.uow() as inner:
            _write_everything(inner, "n-2")

    assert [note["id"] for note in _observed(notes)[0]] == ["n-1", "n-2"]


def test_outside_tests_a_nested_unit_is_only_logged(database_url, db_clock, caplog):
    from weaver.db.database import Database

    with Database(database_url, clock=db_clock, nested_uow="warn") as db:
        with caplog.at_level(logging.WARNING, logger="weaver.db.database"):
            with db.uow(), db.uow() as inner:
                ActionOutbox(inner).initialize(7)

        assert ActionOutbox(db).baseline() == 7
    assert "inside a Unit of Work" in caplog.text


def test_an_autocommit_read_of_the_database_inside_a_unit_fails(database):
    with pytest.raises(NestedUnitOfWork), database.uow() as uow:
        ActionOutbox(uow).initialize(7)
        ActionOutbox(database).baseline()  # would not see the 7 yet

    with database.uow() as uow:
        ActionOutbox(uow).initialize(7)
        assert ActionOutbox(uow).baseline() == 7


def test_a_server_logs_each_nested_line_once(database_url, db_clock, caplog):
    from weaver.db.database import Database

    with Database(database_url, clock=db_clock, nested_uow="warn") as db:
        with caplog.at_level(logging.WARNING, logger="weaver.db.database"):
            for _ in range(3):
                with db.uow(), db.uow():
                    pass
            with db.uow(), db.uow():
                pass

    lines = [r for r in caplog.records if "inside a Unit of Work" in r.getMessage()]
    assert len(lines) == 2
    assert all(__file__ in r.getMessage() for r in lines)


def test_server_processes_raise_only_an_unset_guard_to_warn(monkeypatch):
    from weaver.db import database as module

    monkeypatch.setattr(module, "NESTED_UOW_POLICY", "off")
    monkeypatch.setattr(module, "NESTED_READ_POLICY", "raise")

    module.warn_nested_units()

    assert (module.NESTED_UOW_POLICY, module.NESTED_READ_POLICY) == ("warn", "raise")


def test_an_after_commit_step_runs_only_after_the_commit(notes):
    seen = []
    with notes.uow() as uow:
        uow.conn.execute("INSERT INTO note VALUES ('a', 'kept')")
        uow.after_commit(lambda: seen.append(_observed(notes)[0]))
        assert seen == []
    assert seen == [[{"id": "a", "body": "kept"}]]
    with pytest.raises(RuntimeError), notes.uow() as uow:
        uow.after_commit(lambda: seen.append("rolled back"))
        raise RuntimeError("the unit fails")
    assert len(seen) == 1


def test_a_failing_after_commit_step_keeps_the_commit(notes, caplog):
    def fails():
        raise OSError("synthetic file failure")

    with notes.uow() as uow:
        uow.conn.execute("INSERT INTO note VALUES ('a', 'kept')")
        uow.after_commit(fails)
    assert _observed(notes)[0] == [{"id": "a", "body": "kept"}]
    assert "after-commit step failed: OSError" in caplog.text


def test_a_store_write_hook_registers_its_job_in_the_same_unit(notes):
    notes.on_write("action_outbox", lambda uow: uow.jobs.enqueue("follow.up"))
    with notes.uow() as uow:
        uow.jobs.enqueue("unrelated")  # no store write: no hook
    with pytest.raises(RuntimeError), notes.uow() as uow:
        ActionOutbox(uow).initialize(0)
        raise RuntimeError("rolled back with its hook's job")
    ActionOutbox(notes).initialize(0)
    assert [row["kind"] for row in _observed(notes)[1]] == ["unrelated", "follow.up"]
