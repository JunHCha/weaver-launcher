"""One shared LISTEN connection wakes every phone stream (``ChangeHub``).

Subscribers hold no database connection. They are woken by committed events
of the chosen topics, by a poke from any thread of the process, and every time
the hub's connection is (re)established, since a change committed while it was
not listening was never seen. An unreachable database, or any other failure
of the listener, is retried while anyone is subscribed. Places are keyed: a
new subscription under the same key closes the older one, and none is given
beyond the capacity; a place left taken longer than any stream can last is
taken back when someone joins.
"""

import asyncio
import threading

import psycopg

from weaver.events.hub import ChangeHub, connect


def test_a_hub_that_cannot_connect_retries_and_wakes_its_subscribers_once_it_listens(
    database,
):
    attempts = 0

    async def flaky(url):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise psycopg.OperationalError("database starting")
        return await connect(url)

    async def run():
        hub = ChangeHub(
            database.url,
            topics={"review.created"},
            capacity=2,
            retry_seconds=0.05,
            connect=flaky,
        )
        subscription = hub.join("phone")
        assert subscription is not None and not subscription.woken
        assert await subscription.wait(5)
        assert hub.listening and attempts == 3
        hub.leave(subscription)
        await asyncio.sleep(0.1)
        assert not hub.listening

    asyncio.run(run())


def test_only_the_chosen_topics_and_pokes_wake_subscribers(database):
    def publish(topic):
        with database.uow() as uow:
            uow.publish(topic, subject_id="x", payload={})

    async def run():
        hub = ChangeHub(database.url, topics={"review.created"}, capacity=2)
        subscription = hub.join("phone")
        assert subscription is not None
        assert await subscription.wait(5)  # listening
        subscription.clear()
        await asyncio.to_thread(publish, "job.exhaustion_unhandled")
        assert not await subscription.wait(0.5)
        await asyncio.to_thread(publish, "review.created")
        assert await subscription.wait(5)
        subscription.clear()
        threading.Thread(target=hub.poke).start()
        assert await subscription.wait(5)
        hub.leave(subscription)

    asyncio.run(run())


def test_places_are_keyed_and_limited(database):
    async def run():
        hub = ChangeHub(database.url, topics=(), capacity=2)
        first = hub.join("a")
        second = hub.join("b")
        assert first is not None and second is not None
        assert hub.join("c") is None
        again = hub.join("a")
        assert again is not None and first.closed and not again.closed
        assert hub.subscribed == 2
        hub.leave(first)  # replaced already: frees nothing
        assert hub.subscribed == 2
        hub.leave(again)
        hub.leave(second)
        assert hub.subscribed == 0

    asyncio.run(run())


def test_an_unexpected_failure_of_the_listener_is_retried_while_anyone_is_subscribed(
    database,
):
    attempts = 0

    async def broken_once(url):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("not a database error")
        return await connect(url)

    async def run():
        hub = ChangeHub(
            database.url,
            topics={"review.created"},
            capacity=1,
            retry_seconds=0.05,
            connect=broken_once,
        )
        subscription = hub.join("phone")
        assert subscription is not None
        assert await subscription.wait(5)
        assert hub.listening and attempts == 2
        hub.leave(subscription)

    asyncio.run(run())


def test_a_place_left_taken_longer_than_a_stream_lasts_is_taken_back(database):
    async def run():
        hub = ChangeHub(
            database.url, topics=(), capacity=1, abandoned_after_seconds=0.2
        )
        left_behind = hub.join("a")
        assert left_behind is not None
        assert hub.join("b") is None
        await asyncio.sleep(0.3)
        taken = hub.join("b")
        assert taken is not None and left_behind.closed and not taken.closed
        assert hub.subscribed == 1
        hub.leave(left_behind)  # taken back already: frees nothing
        assert hub.subscribed == 1
        hub.leave(taken)

    asyncio.run(run())
