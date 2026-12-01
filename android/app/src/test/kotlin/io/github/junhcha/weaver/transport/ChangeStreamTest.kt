/**
 * While the app is in front the phone keeps one change stream open and starts one sync for every burst of `changed`
 * signals. It closes the stream in the background and never opens a second one on rotation. Lost connections are
 * retried from 2 s up to a minute, a busy server is not asked again before its `Retry-After` (also when the app leaves
 * and comes back), a stream ended by its lifetime is reopened at once, and a rejected token stops the stream and asks
 * for a new pairing. A stream the server refused for good is not asked again until the app comes back to the front.
 * Time is a virtual clock; the stream is read on its own thread, as in the app.
 */
package io.github.junhcha.weaver.transport

import java.util.concurrent.Executors
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.atomic.AtomicInteger
import org.junit.After
import org.junit.Assert.*
import org.junit.Test

/** A virtual clock: tasks run only when the test advances it. */
internal class ManualTimer : StreamTimer {
    class Task(val due: Long, val delay: Long, val run: () -> Unit)
    private val tasks = mutableListOf<Task>()
    @Volatile private var time = 0L
    override fun now() = time
    override fun after(delayMs: Long, task: () -> Unit): () -> Unit {
        val entry = Task(time + delayMs, delayMs, task)
        synchronized(tasks) { tasks += entry }
        return { synchronized(tasks) { tasks.remove(entry) } }
    }
    fun delays(): List<Long> = synchronized(tasks) { tasks.map { it.delay } }
    fun advance(ms: Long) {
        time += ms
        while (true) {
            val due = synchronized(tasks) { tasks.filter { it.due <= time }.minByOrNull { it.due }?.also { tasks.remove(it) } } ?: break
            due.run()
        }
    }
}

class ChangeStreamTest {
    /** One server stream: the test pushes its frames; [close] (from the phone) makes a blocked read fail. */
    private class FakeStream : EventStream {
        private val frames = LinkedBlockingQueue<Any>()
        @Volatile var closed = false
        private val sent = AtomicInteger()
        private val reads = AtomicInteger()
        fun send(vararg events: String) = events.forEach { sent.incrementAndGet(); frames.put(it) }
        fun end() = frames.put(END)
        fun fail() = frames.put(FAIL)
        /** The phone handled every event sent so far and waits for the next one (each handled event is followed by a read). */
        fun idle() = reads.get() == sent.get() + 1
        override fun next(): String? {
            reads.incrementAndGet()
            val frame = frames.take()
            return when (frame) {
                END -> null
                FAIL, CLOSED -> throw UnreachableException()
                else -> frame as String
            }
        }
        override fun close() { closed = true; frames.put(CLOSED) }
        companion object { val END = Any(); val FAIL = Any(); val CLOSED = Any() }
    }

    /** The server's `/events`: each call answers with the next scripted answer (a stream or an error). */
    private class FakeEvents : MobileApi by unsupported {
        val answers = LinkedBlockingQueue<() -> EventStream>()
        val streams = java.util.Collections.synchronizedList(mutableListOf<FakeStream>())
        val calls = AtomicInteger()
        fun stream(): FakeStream = FakeStream().also { s -> answers.put { s } }
        fun fail(error: Exception) = answers.put { throw error }
        override fun events(): EventStream {
            calls.incrementAndGet()
            val answer = answers.poll() ?: throw UnreachableException()
            return answer().also { streams += it as FakeStream }
        }
    }

    /** The stream's own thread, with a way to wait until it has nothing left to do. */
    private class Reader : java.util.concurrent.Executor {
        private val thread = Executors.newSingleThreadExecutor()
        private val pending = AtomicInteger()
        override fun execute(command: Runnable) {
            pending.incrementAndGet()
            thread.execute { try { command.run() } finally { pending.decrementAndGet() } }
        }
        fun idle() = pending.get() == 0
        fun stop() { thread.shutdownNow() }
    }

    private val timer = ManualTimer()
    private val reader = Reader()
    private val api = FakeEvents()
    private val kicks = AtomicInteger()
    private val refusals = java.util.Collections.synchronizedList(mutableListOf<Pair<String, Boolean>>())
    private var offered = true
    private val stream = ChangeStream({ if (offered) api else null }, { kicks.incrementAndGet() },
        { code, repair -> refusals += code to repair }, timer, reader)

    @After fun stop() { stream.close(); reader.stop() }

    /** Waits for the stream thread (bounded only as a safety net; nothing here depends on how long it takes). */
    private fun eventually(what: String, condition: () -> Boolean) {
        val deadline = System.nanoTime() + 30_000_000_000L
        while (!condition()) {
            check(System.nanoTime() < deadline) { "never: $what" }
            Thread.sleep(1)
        }
    }

    private fun openedOn(server: FakeStream) = eventually("stream opened") { server.idle() && stream.open }
    private fun waiting(): Long { eventually("a retry is waiting") { reader.idle() && timer.delays().isNotEmpty() }; return timer.delays().single() }

    @Test fun aChangedSignalAsksForOneSyncAndABurstOfThemIsMerged() {
        val server = api.stream()
        stream.foreground(); openedOn(server)
        server.send("changed", "changed", "changed")
        eventually("frames read") { server.idle() }
        assertEquals("nothing before the signals are merged", 0, kicks.get())
        timer.advance(ChangeStream.COALESCE_MS)
        assertEquals(1, kicks.get())
        server.send("message", "changed")
        eventually("frames read") { server.idle() }
        timer.advance(ChangeStream.COALESCE_MS)
        assertEquals("only `changed` asks for a sync", 2, kicks.get())
    }

    @Test fun nothingIsOpenedWhileTheServerDoesNotOfferEvents() {
        offered = false
        stream.foreground()
        eventually("attempt done") { reader.idle() }
        assertEquals(0, api.calls.get())
        assertTrue("no retry loop either", timer.delays().isEmpty())
        offered = true
        val server = api.stream()
        stream.reconsider()
        openedOn(server)
        assertEquals(1, api.calls.get())
    }

    @Test fun goingToTheBackgroundClosesTheStreamAndComingBackOpensItAgain() {
        val first = api.stream()
        stream.foreground(); openedOn(first)
        stream.background()
        timer.advance(ChangeStream.GRACE_MS)
        eventually("closed") { reader.idle() }
        assertTrue(first.closed)
        assertFalse(stream.open)
        assertTrue("a stream closed on purpose is not retried", timer.delays().isEmpty())
        val second = api.stream()
        stream.foreground(); openedOn(second)
        assertEquals(2, api.calls.get())
    }

    @Test fun aRotationKeepsTheOneOpenStream() {
        val server = api.stream()
        stream.foreground(); openedOn(server)
        // The old activity stops and the new one starts; a second visible screen never opens a second stream.
        stream.background(); stream.foreground(); stream.foreground(); stream.background()
        timer.advance(ChangeStream.GRACE_MS * 2)
        eventually("settled") { reader.idle() || server.idle() }
        assertFalse(server.closed)
        assertTrue(stream.open)
        assertEquals(1, api.calls.get())
    }

    @Test fun aLostConnectionIsRetriedFromTwoSecondsUpToAMinute() {
        repeat(8) { api.fail(UnreachableException()) }
        stream.foreground()
        val waits = (1..8).map { waiting().also { timer.advance(it) } }
        assertEquals(listOf(2_000L, 4_000L, 8_000L, 16_000L, 32_000L, 60_000L, 60_000L, 60_000L), waits)
        assertEquals(60_000L, waiting())
        assertEquals(9, api.calls.get())
    }

    @Test fun aBusyServerIsAskedAgainOnlyAfterItsRetryAfter() {
        api.fail(ApiException(503, "too_many_streams", true, 5))
        stream.foreground()
        assertEquals(5_000L, waiting())
        val server = api.stream()
        timer.advance(4_999)
        eventually("still waiting") { reader.idle() }
        assertEquals(1, api.calls.get())
        timer.advance(1)
        openedOn(server)
        assertEquals(2, api.calls.get())
    }

    @Test fun aStreamEndedByItsLifetimeIsOpenedAgainAtOnce() {
        val first = api.stream()
        stream.foreground(); openedOn(first)
        val second = api.stream()
        timer.advance(600_000)
        first.end()
        openedOn(second)
        assertTrue("no wait", timer.delays().isEmpty())
    }

    @Test fun aStreamThatEndsRightAwayIsOpenedAgainOnlyAfterABackoff() {
        api.stream().end()
        stream.foreground()
        assertEquals(2_000L, waiting())
    }

    @Test fun aStreamThatRanForAWhileStartsTheBackoffOverWhenItIsLost() {
        repeat(3) { api.fail(UnreachableException()) }
        val server = api.stream()
        stream.foreground()
        repeat(3) { timer.advance(waiting()) }
        openedOn(server)
        timer.advance(ChangeStream.HEALTHY_MS)
        server.fail()
        assertEquals(2_000L, waiting())
    }

    @Test fun aRejectedTokenStopsTheStreamAndAsksForANewPairing() {
        api.fail(ApiException(401, "invalid_token", false))
        stream.foreground()
        eventually("attempt done") { reader.idle() }
        assertEquals(listOf("invalid_token" to true), refusals.toList())
        assertTrue("never retried", timer.delays().isEmpty())
        assertEquals(1, api.calls.get())
    }

    @Test fun aRefusedScopeStopsTheStreamWithoutAskingForANewPairing() {
        api.fail(ApiException(403, "scope_denied", false))
        stream.foreground()
        eventually("attempt done") { reader.idle() }
        assertEquals(listOf("scope_denied" to false), refusals.toList())
        assertTrue(timer.delays().isEmpty())
    }

    @Test fun aRefusedScopeIsNotAskedAgainUntilTheAppComesBackToTheFront() {
        api.fail(ApiException(403, "scope_denied", false))
        stream.foreground()
        eventually("attempt done") { reader.idle() }
        // Every sync reads the capabilities again; that alone never asks the server again.
        stream.reconsider(); stream.reconsider()
        // Nor does a rotation, which never leaves the front.
        stream.background(); stream.foreground()
        eventually("attempts done") { reader.idle() }
        assertEquals(1, api.calls.get())
        val server = api.stream()
        stream.background(); timer.advance(ChangeStream.GRACE_MS)
        stream.foreground(); openedOn(server)
        assertEquals(2, api.calls.get())
    }

    @Test fun aBusyServersRetryAfterStillHoldsWhenTheAppLeavesAndComesBack() {
        api.fail(ApiException(503, "too_many_streams", true, 30))
        stream.foreground()
        assertEquals(30_000L, waiting())
        stream.background(); timer.advance(ChangeStream.GRACE_MS)
        stream.foreground()
        assertEquals("only what is left of the wait", 25_000L, waiting())
        timer.advance(24_999)
        eventually("still waiting") { reader.idle() }
        assertEquals(1, api.calls.get())
        timer.advance(1)
        assertEquals("the backoff goes on where it was", 4_000L, waiting())
        assertEquals(2, api.calls.get())
    }

    @Test fun aStreamClosedOnPurposeDoesNotLengthenTheNextWait() {
        val first = api.stream()
        stream.foreground(); openedOn(first)
        stream.background(); timer.advance(ChangeStream.GRACE_MS)
        eventually("closed") { reader.idle() }
        stream.foreground()
        assertEquals(ChangeStream.MIN_BACKOFF_MS, waiting())
    }

    @Test fun aStreamStillClosingNeverHoldsUpTheNextOne() {
        val (_, readers) = ChangeStream.threads()
        val closing = java.util.concurrent.CountDownLatch(1)
        val next = java.util.concurrent.CountDownLatch(1)
        readers.execute { closing.await() }
        readers.execute { next.countDown() }
        assertTrue("the next attempt ran while the old one was still stuck", next.await(30, java.util.concurrent.TimeUnit.SECONDS))
        closing.countDown()
    }

    @Test fun theStreamReaderSkipsKeepAlivesAndIdsAndDropsACutOffFrame() {
        val text = ": keep-alive\r\n\r\nid: 1\r\nevent: changed\r\ndata: {}\r\n\r\n: keep-alive\n\nevent: changed\ndata: {}\n\nevent: changed\n"
        val reader = SseStream(text.byteInputStream()) {}
        assertEquals("changed", reader.next())
        assertEquals("changed", reader.next())
        assertNull(reader.next())
    }

    companion object {
        private val unsupported = java.lang.reflect.Proxy.newProxyInstance(
            MobileApi::class.java.classLoader, arrayOf(MobileApi::class.java),
        ) { _, _, _ -> throw UnsupportedOperationException() } as MobileApi
    }
}
