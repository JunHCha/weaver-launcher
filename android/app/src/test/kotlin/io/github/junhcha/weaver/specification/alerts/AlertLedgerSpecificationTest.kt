/**
 * HTTP alert receipts become durable before acknowledgement. Reopening the inbox
 * preserves unread bodies and pending receipts; notification crashes and retries
 * cannot silently lose, revive, or repeatedly sound an alert. Server and device
 * identities isolate receipts, while malformed or expired remote data cannot erase
 * local bodies or prevent unrelated work.
 */
package io.github.junhcha.weaver.inbox

import android.Manifest
import android.app.Application
import android.app.NotificationManager
import androidx.test.core.app.ApplicationProvider
import io.github.junhcha.weaver.courier.CourierClient
import io.github.junhcha.weaver.schema.Alert
import io.github.junhcha.weaver.transport.*
import java.io.File
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [26, 36])
class AlertLedgerSpecificationTest {
    private lateinit var app: Application
    private val alert get() = CourierClient.decoded<Alert>(Fx.json("alerts.body").toString())
    private val server = "server-a"
    private val device = "device-a"

    @Before fun setup() {
        app = ApplicationProvider.getApplicationContext()
        File(app.filesDir, "inbox.sqlite3").delete()
        app.getSystemService(NotificationManager::class.java).cancelAll()
    }

    private fun reconcile(db: InboxDatabase, source: String, alerts: List<Alert> = listOf(alert), serverId: String? = null) =
        db.reconcile(emptyList(), alerts, emptySet(), 100, source, false, source, serverId)

    @Test fun sameIdOnAnotherServerAndNewDeviceReceiptAreIsolated() {
        InboxDatabase(app).use { db ->
            reconcile(db, "http:$server", serverId = server)
            db.dismiss(alert.alertId, 101, server)
            db.alertAcknowledged(server, device, alert.alertId)
            reconcile(db, "http:server-b", listOf(alert.copy(message = "다른 서버")), "server-b")
            assertEquals("다른 서버", db.alerts().single().message)
            assertTrue(db.pendingAlertAcks(server, device).isEmpty())
            assertTrue(db.pendingAlertAcks(server, "new-device").isEmpty())
            db.receiveAlert(server, alert, 103, "new-device")
            assertEquals(listOf(alert.alertId), db.pendingAlertAcks(server, "new-device"))
            reconcile(db, "http:$server", serverId = server)
            assertTrue(db.alerts().isEmpty())
        }
    }


    @Test fun crashBeforeNotificationPostRecoversSilentlyAndAfterPostDoesNotRepost() {
        shadowOf(app).grantPermissions(Manifest.permission.POST_NOTIFICATIONS)
        val signature = "$server:${alert.alertId}"
        InboxDatabase(app).use { db ->
            reconcile(db, "http:$server", serverId = server)
            db.prepareAlertsNotification(signature) // crash before Android notify
        }
        val manager = app.getSystemService(NotificationManager::class.java)
        InboxDatabase(app).use { InboxRuntime.notifyAlerts(app, it) }
        val notification = manager.activeNotifications.single().notification
        assertEquals(android.app.Notification.GROUP_ALERT_SUMMARY, notification.groupAlertBehavior)
        InboxDatabase(app).use { it.prepareAlertsNotification(signature) } // crash after notify before pending clear
        InboxDatabase(app).use { InboxRuntime.notifyAlerts(app, it) }
        assertSame(notification, manager.activeNotifications.single().notification)
        InboxDatabase(app).use { assertEquals("", it.setting("alert_pending")) }
    }


    @Test fun httpAckFollowsReceiptCommitSurvivesAdapterLossAndIgnoresReviewRoute() {
        FakeMobileServer().use { remote ->
            remote.serve("alerts.list", "alerts.receipt")
            val spool = SpoolFolder(File(app.cacheDir, "alert-spool"))
            val state = TransportState(File(app.cacheDir, "alert-state.json"))
            val ledger = TransportRuntime.inboxAlertLedger(app, server, device)
            fun exchange() = HttpExchange(HttpsMobileApi(FakeMobileServer.pairing(remote)), spool, state,
                { if (it == TransportFeature.ALERT) TransportRoute.HTTP else TransportRoute.FILES }, { true }, ledger)
            exchange().pull()
            InboxDatabase(app).use { assertEquals(listOf(alert), it.alertBodies(server)) }
            assertEquals(0, remote.count("/ack"))
            spool.delete("proposals", "alert_${alert.alertId}.json")
            // A new exchange after process death finds receipt work in SQLite, not the adapter/state.json.
            exchange().push()
            assertEquals(1, remote.count("/ack"))
            assertTrue(ledger.pending().isEmpty())
            assertTrue(remote.requests.none { "/reviews" in it })
            remote.reset("alerts.list"); remote.serve("alerts.received_list")
            exchange().pull()
            InboxDatabase(app).use { assertEquals(listOf(alert), it.alertBodies(server)) }
        }
    }


    @Test fun failedReceiptCommitCannotAckAndCanRetry() {
        FakeMobileServer().use { remote ->
            remote.serve("alerts.list", "alerts.receipt")
            val real = TransportRuntime.inboxAlertLedger(app, server, device)
            val ledger = object : AlertLedger by real {
                override fun receive(alert: Alert) { throw android.database.sqlite.SQLiteException("synthetic disk failure") }
            }
            val exchange = HttpExchange(HttpsMobileApi(FakeMobileServer.pairing(remote)), SpoolFolder(File(app.cacheDir, "fail-spool")),
                TransportState(File(app.cacheDir, "fail-state.json")), { TransportRoute.HTTP }, { true }, ledger)
            exchange.pull(); exchange.push()
            assertTrue(exchange.summary.retry)
            assertEquals(0, remote.count("/ack"))
            assertTrue(real.pending().isEmpty())
            val retry = HttpExchange(HttpsMobileApi(FakeMobileServer.pairing(remote)), SpoolFolder(File(app.cacheDir, "fail-spool")),
                TransportState(File(app.cacheDir, "fail-state.json")), { TransportRoute.HTTP }, { true }, real)
            retry.pull()
            InboxDatabase(app).use { assertEquals(listOf(alert), it.alertBodies(server)) }
            retry.push()
            assertEquals(1, remote.count("/ack"))
            assertTrue(real.pending().isEmpty())
        }
    }


    @Test fun crashAfterServerAckBeforeLocalCompletionReplaysTheSameAck() {
        FakeMobileServer().use { remote ->
            remote.serve("alerts.receipt", "alerts.receipt_retry")
            val real = TransportRuntime.inboxAlertLedger(app, server, device)
            real.receive(alert)
            val crash = object : AlertLedger by real {
                override fun acknowledged(alertId: String, occurrences: Int) { throw android.database.sqlite.SQLiteException("simulated crash") }
            }
            val spool = SpoolFolder(File(app.cacheDir, "ack-crash-spool"))
            val state = TransportState(File(app.cacheDir, "ack-crash-state.json"))
            fun exchange(ledger: AlertLedger) = HttpExchange(HttpsMobileApi(FakeMobileServer.pairing(remote)), spool, state,
                { if (it == TransportFeature.ALERT) TransportRoute.HTTP else TransportRoute.FILES }, { true }, ledger)
            assertTrue(exchange(crash).push().retry)
            assertEquals(listOf(alert.alertId), real.pending())
            exchange(real).push()
            assertEquals(2, remote.count("/ack"))
            val acks = remote.queries.filter { it.first.contains("/ack") }
            assertEquals(acks.first(), acks.last())
            assertTrue(real.pending().isEmpty())
        }
    }


    @Test fun expiredBodyAndAckNeverDeleteThePhonesBody() {
        FakeMobileServer().use { remote ->
            remote.serve("alerts.expired_body", "alerts.expired_ack")
            val api = HttpsMobileApi(FakeMobileServer.pairing(remote))
            val ledger = TransportRuntime.inboxAlertLedger(app, server, device)
            ledger.receive(alert)
            val error = assertThrows(ApiException::class.java) { api.alert(alert.alertId) }
            assertEquals(410, error.status)
            assertEquals("alert_body_expired", error.code)
            val exchange = HttpExchange(api, SpoolFolder(File(app.cacheDir, "expired-spool")),
                TransportState(File(app.cacheDir, "expired-state.json")),
                { if (it == TransportFeature.ALERT) TransportRoute.HTTP else TransportRoute.FILES }, { true }, ledger)
            exchange.push()
            assertFalse(exchange.summary.retry)
            assertTrue(ledger.pending().isEmpty())
            InboxDatabase(app).use { assertEquals(listOf(alert), it.alertBodies(server)) }
        }
    }


    @Test fun malformedItemBlocksOnlyItsIdAndCursorIsDiagnosticOnly() {
        FakeMobileServer().use { remote ->
            val badId = "alt_01ARZ3NDEKTSV4RRFFQ69G5FA1"
            remote.serveDerived("alerts.list") {
                val bad = kotlinx.serialization.json.JsonObject(Fx.json("alerts.body") + mapOf(
                    "alert_id" to kotlinx.serialization.json.JsonPrimitive(badId),
                    "message" to kotlinx.serialization.json.JsonPrimitive("")))
                kotlinx.serialization.json.buildJsonObject {
                    put("items", kotlinx.serialization.json.JsonArray(listOf(bad, Fx.json("alerts.body"))))
                    put("next_cursor", kotlinx.serialization.json.JsonPrimitive("future-cursor"))
                }
            }
            remote.serve("actions.list")
            val ledger = TransportRuntime.inboxAlertLedger(app, server, device)
            val spool = SpoolFolder(File(app.cacheDir, "mixed-spool"))
            val state = TransportState(File(app.cacheDir, "mixed-state.json"))
            val exchange = HttpExchange(HttpsMobileApi(FakeMobileServer.pairing(remote)), spool, state,
                { if (it == TransportFeature.VERDICT || it == TransportFeature.CAPTURE) TransportRoute.FILES else TransportRoute.HTTP }, { true }, ledger)
            exchange.pull()
            assertEquals(setOf("alert:$badId"), state.load().blocked.keys)
            assertEquals("alert_cursor_ignored", exchange.summary.rejected["list:alerts"])
            assertEquals(listOf(alert.alertId), ledger.pending())
            assertTrue(spool.list("proposals").isEmpty())
            assertEquals(1, remote.count("/actions"))
        }
    }


    @Test fun malformedEnvelopeDoesNotBlockActionReviewOrPipelineAndCanRecover() {
        FakeMobileServer().use { remote ->
            remote.serveDerived("alerts.list") { kotlinx.serialization.json.JsonArray(emptyList()) }
            remote.serve("reviews.list", "reviews.get_revision", "actions.list")
            val ledger = TransportRuntime.inboxAlertLedger(app, server, device)
            val state = TransportState(File(app.cacheDir, "envelope-state.json"))
            val spool = SpoolFolder(File(app.cacheDir, "envelope-spool"))
            fun exchange() = HttpExchange(HttpsMobileApi(FakeMobileServer.pairing(remote)), spool, state,
                { TransportRoute.HTTP }, { it == ServerFeature.ALERTS }, ledger)
            val result = exchange().pull()
            assertEquals("invalid_read_response", result.errorCode)
            assertTrue(state.load().blocked.isEmpty())
            assertEquals(1, remote.count("/actions"))
            assertTrue(spool.list("proposals").any { it.name.endsWith(".r1.json") })
            remote.reset("alerts.list"); remote.serve("alerts.list")
            exchange().pull()
            assertEquals(listOf(alert.alertId), ledger.pending())
        }
    }


    @Test fun onlyHttpReceiptForThisDeviceCanAckAnd404PreservesBody() {
        FakeMobileServer().use { remote ->
            val ledger = TransportRuntime.inboxAlertLedger(app, server, device)
            InboxDatabase(app).use { db ->
                db.receiveAlert(server, alert, 1)
                assertTrue(db.pendingAlertAcks(server, device).isEmpty())
                db.receiveAlert(server, alert, 2, "other-device")
                assertTrue(db.pendingAlertAcks(server, device).isEmpty())
            }
            ledger.receive(alert)
            remote.failWith("/ack", "alerts.unknown_ack")
            val state = TransportState(File(app.cacheDir, "unknown-state.json"))
            val exchange = HttpExchange(HttpsMobileApi(FakeMobileServer.pairing(remote)), SpoolFolder(File(app.cacheDir, "unknown-spool")), state,
                { if (it == TransportFeature.ALERT) TransportRoute.HTTP else TransportRoute.FILES }, { true }, ledger)
            exchange.push(); exchange.push()
            assertEquals(1, remote.count("/ack"))
            assertTrue(state.load().blocked.isEmpty())
            assertTrue(ledger.pending().isEmpty())
            InboxDatabase(app).use { assertEquals(listOf(alert), it.alertBodies(server)) }
        }
    }

}
