/**
 * A paired phone verifies the server identity before sending. Queued captures
 * survive offline runs and lost replies without duplicate uploads. A lost
 * device key requires pairing again.
 * No selected SAF folder is required for these HTTP journeys.
 */
package io.github.junhcha.weaver.transport

import android.content.Context
import androidx.test.core.app.ApplicationProvider
import androidx.work.ListenableWorker
import androidx.work.testing.WorkManagerTestInitHelper
import io.github.junhcha.weaver.courier.CourierClient
import io.github.junhcha.weaver.courier.CourierDatabase
import io.github.junhcha.weaver.courier.CourierWorker
import io.github.junhcha.weaver.courier.MemoryFolder
import io.github.junhcha.weaver.inbox.InboxRuntime
import io.github.junhcha.weaver.phone.PhoneReadModels
import io.github.junhcha.weaver.review.ReviewRuntime
import io.github.junhcha.weaver.review.ReviewStatus
import io.github.junhcha.weaver.schema.*
import io.github.junhcha.weaver.storage.AppStorage
import java.io.File
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonObject
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** The whole phone path against a server that answers only with the shared fixtures. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class HttpTransportSpecificationTest {
    @get:Rule val tmp = TemporaryFolder()
    private lateinit var context: Context
    private lateinit var server: FakeMobileServer
    private val extra = mutableListOf<FakeMobileServer>()
    private val id = Fx.captureId
    private val uploadFlow = arrayOf("captures.receipt_before_upload", "captures.payload_staged", "captures.manifest_stored")
    private val captureOnly = mapOf("capture" to "http", "review" to "files", "action" to "files")
    private val allHttp = mapOf("capture" to "http", "review" to "http", "action" to "http")

    @Before fun setup() {
        context = ApplicationProvider.getApplicationContext()
        listOf("transport", "transport-last", "courier").forEach { context.getSharedPreferences(it, Context.MODE_PRIVATE).edit().clear().commit() }
        File(context.filesDir, "courier.sqlite3").delete()
        AppStorage.exchangeDir(context).deleteRecursively()
        TransportRuntime.secretBox = { ReverseBox() }
        WorkManagerTestInitHelper.initializeTestWorkManager(context)
        server = FakeMobileServer()
    }
    @After fun stop() {
        server.close(); extra.forEach { it.close() }
        assertEquals("the phone sent what the fixtures expect", emptyList<String>(), (server.mismatches + extra.flatMap { it.mismatches }).toList())
    }

    /**
     * Pairs with a server from before the files transport was removed (only [transports] offered, mixed routes)
     * and lets its capabilities decide the routes, exactly as the worker does.
     */
    private fun pairFollowing(transports: Map<String, String> = captureOnly, features: Map<String, Boolean> = emptyMap(), on: FakeMobileServer = server) {
        on.olderServer(transports, features)
        TransportRuntime.pair(context, FakeMobileServer.code(on))
        TransportRuntime.refresh(context)
    }

    /** A capture as the phone stores it: the fixture manifest, its payload staged in the app, recorded in the capture log. */
    private fun capture(manifest: Manifest = Fx.manifest): Manifest {
        val staged = File(context.filesDir, "staged-${manifest.captureId}.txt").apply { writeText(Fx.payloadText) }
        CourierDatabase(context).use { it.prepare("content://fixture/${manifest.captureId}", manifest, staged) }
        return manifest
    }

    private fun run(): ListenableWorker.Result = CourierWorker.run(context, network = true)

    @Test fun pairingTrustsOnlyTheServerWhoseCertificateChainsToTheCodesCa() {
        val foreign = FakeMobileServer(pki = TestPki.create()).also { extra += it }
        assertThrows(PinMismatchException::class.java) { TransportRuntime.pair(context, FakeMobileServer.code(foreign, pki = TestPki.default)) }
        assertFalse(TransportRuntime.settings(context).paired)
        assertThrows(ApiException::class.java) { TransportRuntime.pair(context, FakeMobileServer.code(server, token = "wvr_" + "9".repeat(43))) }
        assertFalse(TransportRuntime.settings(context).paired)
        assertThrows("the code names another server than the one that answered", PairingException::class.java) {
            TransportRuntime.pair(context, FakeMobileServer.code(server, serverId = "srv_other"))
        }
        assertFalse(TransportRuntime.settings(context).paired)
        val result = TransportRuntime.pair(context, FakeMobileServer.code(server))
        assertEquals(server.serverId, result.serverId)
        assertTrue(TransportRuntime.settings(context).paired)
    }

    @Test fun aLostKeystoreKeyShowsPairAgainNotConnected() {
        pairFollowing()
        TransportRuntime.secretBox = { LostKeyBox() }
        assertNull(TransportRuntime.api(context))
        assertTrue(TransportRuntime.settings(context).needsRepair)
        assertNull(TransportRuntime.exchange(context))
    }

    // ---- queue: offline, retry, idempotence ----

    @Test fun aCaptureQueuesWhileTheMacIsOffAndArrivesOnceWhenItReturns() {
        pairFollowing(); server.serve(*uploadFlow)
        server.offline = true
        capture()
        assertEquals(ListenableWorker.Result.retry(), run())
        val settings = TransportRuntime.settings(context)
        assertEquals("unreachable", settings.lastError)
        assertEquals(1, TransportRuntime.queue(context).captures)
        val spool = TransportRuntime.spool(context)
        assertTrue(spool.exists("outbox", "$id.json"))
        assertTrue(spool.exists("outbox", Fx.manifest.payload))
        server.offline = false
        assertEquals(ListenableWorker.Result.success(), run())
        assertEquals(0, TransportRuntime.queue(context).captures)
        assertNull(settings.lastError)
        assertTrue(settings.lastSyncAt > 0)
        CourierDatabase(context).use { db -> assertEquals("RECEIVED", db.captures().single().state) }
        run()
        assertEquals("a finished capture is not uploaded again", 1, server.count("/payload"))
    }

    @Test fun lostResponsesAcrossRunsNeverDuplicateOrLoseACapture() {
        pairFollowing(); server.serve("captures.receipt_before_upload", "captures.receipt", "captures.payload_staged", "captures.manifest_stored")
        capture()
        server.dropResponse.add("/manifest")
        assertEquals(ListenableWorker.Result.retry(), run())
        assertEquals(ListenableWorker.Result.success(), run())
        assertEquals(1, server.count("/manifest"))
        assertTrue(server.count("/receipt") >= 2)
        assertEquals(1, server.count("/payload"))
        CourierDatabase(context).use { db -> assertEquals("RECEIVED", db.captures().single().state) }
    }

}
