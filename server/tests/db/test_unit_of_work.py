"""One Unit of Work commits domain rows, new jobs and events together or not at all.

A request or worker step writes its domain change, registers the next job and
publishes an event in one transaction. Either everything becomes visible at
once, or (on any exception, including a failing statement) nothing does: no
orphan job runs for a change that was never saved, and no event announces it.
"""

import pytest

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
