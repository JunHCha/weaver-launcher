/**
 * A paired phone in front reads the server's change stream over the pinned connection and queues a sync when it
 * says `changed`. Without `features.events` (an older server) nothing is opened and the periodic sync is the only
 * path, as before. A busy server is not asked again before its `Retry-After`, a rejected token stops the stream
 * and shows that the phone must pair again, and a refused scope is not asked again on every capabilities read.
 */
package io.github.junhcha.weaver.transport

import android.content.Context
import androidx.test.core.app.ApplicationProvider
import androidx.work.WorkManager
import androidx.work.testing.WorkManagerTestInitHelper
import io.github.junhcha.weaver.storage.AppStorage
import java.io.File
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class ChangeStreamSpecificationTest {
    private lateinit var context: Context
    private lateinit var server: FakeMobileServer
    private val timer = ManualTimer()

    @Before fun setup() {
        context = ApplicationProvider.getApplicationContext()
        listOf("transport", "transport-last", "courier").forEach { context.getSharedPreferences(it, Context.MODE_PRIVATE).edit().clear().commit() }
        AppStorage.exchangeDir(context).deleteRecursively()
        File(context.filesDir, "courier.sqlite3").delete()
        TransportRuntime.secretBox = { ReverseBox() }
        // The stream is read on the calling thread here: every fixture stream is finite, so nothing blocks.
        TransportRuntime.streamThreads = { timer to java.util.concurrent.Executor { it.run() } }
        TransportRuntime.resetChangeStream()
        WorkManagerTestInitHelper.initializeTestWorkManager(context)
        server = FakeMobileServer()
    }

    @After fun stop() {
        TransportRuntime.resetChangeStream()
        TransportRuntime.streamThreads = { ChangeStream.threads() }
        server.close()
        assertEquals("the phone sent what the fixtures expect", emptyList<String>(), server.mismatches.toList())
    }

    private fun pair(events: Boolean) {
        server.capabilities(features = mapOf("events" to events))
        TransportRuntime.pair(context, FakeMobileServer.code(server))
    }

    private fun syncsQueued() = WorkManager.getInstance(context).getWorkInfosByTag("transport-immediate").get().size

    @Test fun aChangedSignalQueuesOneSync() {
        pair(events = true)
        server.serve("events.stream")
        TransportRuntime.foreground(context)
        assertEquals(1, server.count("GET /mobile/v1/events"))
        assertEquals(0, syncsQueued())
        timer.advance(ChangeStream.COALESCE_MS)
        assertEquals(1, syncsQueued())
        // The recorded stream ends at once: that is not a healthy lifetime, so the next try waits.
        assertTrue(ChangeStream.MIN_BACKOFF_MS in timer.delays())
    }

    @Test fun anOlderServerWithoutEventsGetsNoStreamAndThePeriodicSyncStays() {
        pair(events = false)
        TransportRuntime.schedule(context)
        TransportRuntime.foreground(context)
        timer.advance(ChangeStream.MAX_BACKOFF_MS)
        assertEquals(0, server.count("/events"))
        assertFalse(TransportRuntime.changeStream(context).open)
        val periodic = WorkManager.getInstance(context).getWorkInfosForUniqueWork("transport-periodic").get()
        assertEquals(1, periodic.size)
        assertFalse(periodic.single().state.isFinished)
    }

    @Test fun theStreamStartsOnceTheServerAnnouncesEvents() {
        pair(events = false)
        TransportRuntime.foreground(context)
        assertEquals(0, server.count("/events"))
        server.capabilities(features = mapOf("events" to true))
        server.serve("events.stream")
        TransportRuntime.refresh(context)
        assertEquals(1, server.count("GET /mobile/v1/events"))
    }

    @Test fun aBusyServerIsNotAskedAgainBeforeItsRetryAfter() {
        pair(events = true)
        server.failWith("/events", "events.too_many_streams")
        TransportRuntime.foreground(context)
        assertEquals(listOf(5_000L), timer.delays())
        timer.advance(4_999)
        assertEquals(1, server.count("/events"))
        timer.advance(1)
        assertEquals(2, server.count("/events"))
    }

    @Test fun aRejectedTokenStopsTheStreamAndAsksForANewPairing() {
        pair(events = true)
        server.failWith("/events", "errors.invalid_token")
        TransportRuntime.foreground(context)
        assertTrue(TransportRuntime.settings(context).needsRepair)
        timer.advance(ChangeStream.MAX_BACKOFF_MS)
        assertEquals("never retried", 1, server.count("/events"))
        assertTrue(timer.delays().isEmpty())
    }

    @Test fun aRefusedScopeStopsTheStreamButKeepsThePairing() {
        pair(events = true)
        server.failWith("/events", "events.scope_denied")
        TransportRuntime.foreground(context)
        assertFalse(TransportRuntime.settings(context).needsRepair)
        assertTrue(timer.delays().isEmpty())
        TransportRuntime.refresh(context)
        assertEquals("a sync's capabilities read does not ask again", 1, server.count("/events"))
    }
}
