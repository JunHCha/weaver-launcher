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
class AlertLedgerTest {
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

    @Test fun wikiAlertUpdatesKeepOneBodyAndQueueTheRevisionRead() {
        val first = alert.copy(packageId = "wiki:abc", threadId = "wiki-overwrite", subjectTitle = "사람별 연락", subjectKind = "wiki_page", wikiPath = "Weaver/사람별 연락.md")
        val updated = first.copy(occurrences = 2, lastAt = "2026-11-29T12:00:00Z")
        InboxDatabase(app).use { db ->
            db.selectAlertSource("http:$server", server)
            db.receiveAlert(server, first, 100, device)
            db.alertAcknowledged(server, device, first.alertId)
            db.receiveAlert(server, updated, 101, device)
            assertEquals(listOf(updated), db.alertBodies(server))
            assertEquals(2, db.alerts().single().occurrences)
            assertEquals(listOf(first.alertId), db.pendingAlertAcks(server, device))
            db.markAlertRead(server, first.alertId, 102)
            assertEquals(listOf(first.alertId to 2), db.pendingSeen(server))
            db.receiveAlert(server, first, 103, device)
            assertEquals(listOf(updated), db.alertBodies(server))
            assertThrows(IllegalStateException::class.java) { db.receiveAlert(server, updated.copy(message = "변경"), 104, device) }
        }
    }

    @Test fun newWikiOccurrenceReopensClosedAlertAndClearsOldConfirmation() {
        val first = alert.copy(packageId = "wiki:abc", threadId = "wiki-overwrite")
        val updated = first.copy(occurrences = 2, lastAt = "2026-11-29T12:00:00Z")
        InboxDatabase(app).use { db ->
            db.selectAlertSource("http:$server", server)
            db.receiveAlert(server, first, 100, device)
            db.markAlertsNotified()
            assertTrue(db.dismiss(first.alertId, 101, server))
            assertEquals(listOf(first.alertId to 1), db.pendingSeen(server))
            db.receiveAlert(server, updated, 102, device)
            val visible = db.alerts().single()
            assertEquals(2, visible.occurrences)
            assertFalse(visible.notified)
            assertTrue(db.pendingSeen(server).isEmpty())
            db.readableDatabase.rawQuery("SELECT read_at, closed_at FROM alert_ledger WHERE server_id=? AND alert_id=?", arrayOf(server, first.alertId)).use {
                assertTrue(it.moveToFirst()); assertTrue(it.isNull(0)); assertTrue(it.isNull(1))
            }
        }
    }

    @Test fun rollbackKeepsUnreadBodyAndNeverRevivesClosedOrPostedIds() {
        val closed = alert.copy(alertId = "alt_01ARZ3NDEKTSV4RRFFQ69G5FA1")
        InboxDatabase(app).use { db ->
            db.bindAlertSource("saf:tree", server)
            reconcile(db, "http:$server", listOf(alert, closed), server)
            db.markAlertsNotified()
            assertTrue(db.dismiss(closed.alertId, 102, server))
            db.alertAcknowledged(server, device, alert.alertId)
        }
        InboxDatabase(app).use { db ->
            assertEquals(listOf("alert_${closed.alertId}.json"), reconcile(db, "saf:tree", listOf(alert, closed)))
            val unread = db.alerts().single()
            assertEquals(alert.message, unread.message)
            assertTrue(unread.notified)
            // Empty snapshots and a disappearing adapter do not remove the unread body.
            repeat(3) { reconcile(db, "saf:tree", emptyList()) }
            assertEquals(alert.alertId, db.alerts().single().alertId)
            assertEquals(listOf("alert_${closed.alertId}.json"), reconcile(db, "saf:tree", listOf(alert, closed)))
            db.readableDatabase.rawQuery("SELECT read_at FROM alert_ledger WHERE server_id=? AND alert_id=?", arrayOf(server, alert.alertId)).use {
                assertTrue(it.moveToFirst()); assertTrue(it.isNull(0))
            }
        }
    }

    @Test fun fileHistoryBindsOnceAndMergesCloseAndPostIntoHttpHistory() {
        InboxDatabase(app).use { db ->
            reconcile(db, "saf:tree")
            db.markAlertsNotified()
            db.dismiss(alert.alertId, 101)
            db.receiveAlert(server, alert, 102, device)
            db.bindAlertSource("saf:tree", server)
            reconcile(db, "http:$server", serverId = server)
            assertTrue(db.alerts().isEmpty())
            assertEquals(listOf(alert.alertId), db.pendingAlertAcks(server, device))
            assertThrows(IllegalStateException::class.java) { db.bindAlertSource("saf:tree", "server-b") }
        }
    }

    @Test fun conflictingBodyRollsBackReconcileAndDoesNotOverwriteHistory() {
        InboxDatabase(app).use { db ->
            reconcile(db, "tree")
            assertThrows(IllegalStateException::class.java) { reconcile(db, "tree", listOf(alert.copy(message = "conflict"))) }
            assertEquals(alert.message, db.alerts().single().message)
        }
    }

    @Test fun upgradeFromV3PreservesClosedPostedAndTemporarilyAbsentBodies() {
        android.database.sqlite.SQLiteDatabase.openOrCreateDatabase(File(app.filesDir, "inbox.sqlite3"), null).use { old ->
            val schema = javaClass.classLoader!!.getResource("inbox-v3.sql")!!.readText().lineSequence().filterNot { it.startsWith("--") }.joinToString("\n")
            schema.split(";").filter { it.isNotBlank() }.forEach { old.execSQL(it) }
            old.execSQL("INSERT INTO settings VALUES(?, ?)", arrayOf("tree", "saf:tree"))
            old.execSQL("""INSERT INTO alerts(alert_id, package_id, thread_id, message, created_at, state, first_seen, changed_at, notified)
                VALUES(?, ?, ?, ?, ?, ?, 1, 1, 1)""", arrayOf(alert.alertId, alert.packageId, alert.threadId, alert.message, alert.createdAt, InboxDatabase.ABSENT))
            val closed = alert.copy(alertId = "alt_01ARZ3NDEKTSV4RRFFQ69G5FA1")
            old.execSQL("""INSERT INTO alerts(alert_id, package_id, thread_id, message, created_at, state, first_seen, changed_at, notified)
                VALUES(?, ?, ?, ?, ?, ?, 1, 1, 1)""", arrayOf(closed.alertId, closed.packageId, closed.threadId, closed.message, closed.createdAt, InboxDatabase.DISMISSED))
            old.execSQL("INSERT INTO alerts VALUES(?, ?, ?, ?, ?, ?, 0, 1, 1, 0)", arrayOf("invalid-id", "p", "t", "", "bad-time", InboxDatabase.ACTIVE))
            old.execSQL("INSERT INTO reviews VALUES('kept-review', 1, 'kept', 'REVIEW', 0, 'ACTIVE', 1, 1, 0, 0)")
            old.version = 3
        }
        InboxDatabase(app).use { db ->
            assertEquals(alert.alertId, db.alerts().single().alertId)
            assertTrue(db.alerts().single().notified)
            db.bindAlertSource("saf:tree", server)
            reconcile(db, "http:$server", serverId = server)
            assertEquals(alert.message, db.alerts().single().message)
            assertTrue(db.pendingAlertAcks(server, device).isEmpty())
            assertEquals("kept-review", db.reviews().single().packageId)
            db.readableDatabase.rawQuery("SELECT message FROM alerts WHERE alert_id='invalid-id'", null).use { assertTrue(it.moveToFirst()) }
        }
    }

    @Test fun explicitVersionedAlertRouteIsIndependentAndNeverDualActive() {
        val box = object : SecretBox {
            override fun seal(plain: ByteArray) = plain
            override fun open(sealed: ByteArray) = sealed
        }
        val settings = TransportSettings(app.getSharedPreferences("alert-route", 0), box)
        settings.pair(Pairing("https://synthetic", server, device, "synthetic-token", "0".repeat(64), byteArrayOf(1)))
        // Servers from before the files transport was removed: one without the alert route, one with it.
        val old = FakeMobileServer.olderCapabilities(mapOf("capture" to "http", "review" to "files", "action" to "files"))
        val reviewOnly = kotlinx.serialization.json.JsonObject(old + ("transports" to kotlinx.serialization.json.JsonObject(
            mapOf("review" to kotlinx.serialization.json.JsonPrimitive("http")))))
        settings.applyCapabilities(reviewOnly)
        assertEquals(TransportRoute.FILES, settings.route(TransportFeature.ALERT))
        val enabled = FakeMobileServer.olderCapabilities(
            mapOf("capture" to "files", "review" to "files", "action" to "files", "alert" to "http"))
        settings.applyCapabilities(kotlinx.serialization.json.JsonObject(enabled - "schema_versions"))
        assertEquals(TransportRoute.FILES, settings.route(TransportFeature.ALERT))
        settings.applyCapabilities(enabled)
        assertEquals(TransportRoute.HTTP, settings.route(TransportFeature.ALERT))
        assertEquals(TransportRoute.FILES, settings.route(TransportFeature.VERDICT))
        val files = io.github.junhcha.weaver.courier.MemoryFolder()
        val spool = SpoolFolder(File(app.cacheDir, "routes-spool"))
        val name = "alert_${alert.alertId}.json"
        files.put("proposals", name, io.github.junhcha.weaver.schema.WeaverCodec.encode(alert.copy(message = "files")))
        spool.put("proposals", name, io.github.junhcha.weaver.schema.WeaverCodec.encode(alert).toByteArray())
        val routed = RoutedFolder(files, spool, settings::route, settings::feature)
        assertEquals(1, routed.list("proposals").size)
        assertEquals(alert.message, CourierClient.decoded<Alert>(routed.read("proposals", name).reader().use { it.readText() }).message)
        settings.applyCapabilities(old)
        assertEquals(1, routed.list("proposals").size)
        assertEquals("files", CourierClient.decoded<Alert>(routed.read("proposals", name).reader().use { it.readText() }).message)
    }

    @Test fun alertSourceAndBodyFailuresDoNotRollBackReviews() {
        val review = CourierClient.decoded<io.github.junhcha.weaver.schema.ReviewPackage>(Fx.json("reviews.get_revision").toString())
        InboxDatabase(app).use { db ->
            reconcile(db, "tree", serverId = server)
            assertThrows(IllegalStateException::class.java) {
                db.reconcile(listOf(review), listOf(alert), emptySet(), 200, "tree", false, serverId = "other-server")
            }
            assertEquals(review.packageId, db.reviews().single().packageId)
            assertThrows(IllegalStateException::class.java) {
                db.reconcile(listOf(review.copy(revision = 2)), listOf(alert.copy(message = "conflict")), emptySet(), 300, "tree", false, serverId = server)
            }
            assertEquals(2L, db.reviews().single().revision)
            db.writableDatabase.execSQL("DROP TABLE alert_sources")
            assertThrows(android.database.sqlite.SQLiteException::class.java) {
                db.reconcile(listOf(review.copy(revision = 3)), emptyList(), emptySet(), 400, "tree", false)
            }
            assertEquals(3L, db.reviews().single().revision)
        }
    }

    @Test fun bindErrorsPreserveCapabilityRoutesAndHaveDistinctPairingWarnings() {
        val oldBox = TransportRuntime.secretBox
        try {
            TransportRuntime.secretBox = { object : SecretBox {
                override fun seal(plain: ByteArray) = plain
                override fun open(sealed: ByteArray) = sealed
            } }
            val settings = TransportRuntime.settings(app)
            settings.pair(Pairing("https://synthetic", server, device, "synthetic-token", "0".repeat(64), byteArrayOf(1)))
            val files = io.github.junhcha.weaver.courier.MemoryFolder()
            InboxDatabase(app).use { it.bindAlertSource(files.identity, "other-server") }
            val caps = kotlinx.serialization.json.JsonObject(Fx.json("alerts.enabled_capabilities") + ("transports" to
                kotlinx.serialization.json.JsonObject(TransportFeature.entries.associate { it.wire to kotlinx.serialization.json.JsonPrimitive("http") })))
            assertEquals("alert_source_server_conflict", TransportRuntime.applyServerCapabilities(app, server, caps, files))
            assertEquals(TransportRoute.HTTP, settings.route(TransportFeature.ALERT))
            TransportFeature.entries.forEach { assertEquals(TransportRoute.HTTP, settings.route(it)) }
            assertTrue(settings.paired)
            assertNotEquals(TransportRuntime.alertPairingWarning("alert_source_server_conflict"), TransportRuntime.alertPairingWarning("alert_body_conflict"))
            val bodyFiles = io.github.junhcha.weaver.courier.MemoryFolder().apply { root = "memory://body-conflict" }
            InboxDatabase(app).use {
                reconcile(it, bodyFiles.identity, listOf(alert.copy(message = "file body")))
                it.receiveAlert(server, alert, 200, device)
            }
            assertEquals("alert_body_conflict", TransportRuntime.applyServerCapabilities(app, server, caps, bodyFiles))
            TransportFeature.entries.forEach { assertEquals(TransportRoute.HTTP, settings.route(it)) }
            InboxDatabase(app).use { it.writableDatabase.execSQL("DROP TABLE alert_sources") }
            assertEquals("alert_store_unavailable", TransportRuntime.applyServerCapabilities(app, server, caps, files))
            assertEquals(TransportRoute.HTTP, settings.route(TransportFeature.ALERT))
        } finally { TransportRuntime.secretBox = oldBox }
    }

    @Test fun equivalentJsonIsNotAConflictAndClosedBodiesExpireAtThirtyDaysOnly() {
        InboxDatabase(app).use { db ->
            reconcile(db, "tree", serverId = server)
            val text = io.github.junhcha.weaver.schema.WeaverCodec.encode(alert)
            db.writableDatabase.execSQL("UPDATE alert_ledger SET body=?", arrayOf("  $text\n"))
            db.receiveAlert(server, alert, 1, device)
            val closed = alert.copy(alertId = "alt_01ARZ3NDEKTSV4RRFFQ69G5FA1")
            db.receiveAlert(server, closed, 1)
            db.dismiss(closed.alertId, 10, server)
            val cutoff = 10 + 30L * 86_400_000L
            db.pruneClosedAlerts(cutoff - 1)
            db.readableDatabase.rawQuery("SELECT body FROM alert_ledger WHERE alert_id=?", arrayOf(closed.alertId)).use { assertTrue(it.moveToFirst()); assertTrue(it.getString(0).isNotEmpty()) }
            db.pruneClosedAlerts(cutoff)
            db.readableDatabase.rawQuery("SELECT body FROM alert_ledger WHERE alert_id=?", arrayOf(closed.alertId)).use { assertTrue(it.moveToFirst()); assertEquals("", it.getString(0)) }
            db.receiveAlert(server, closed, cutoff + 1)
            assertEquals(listOf("alert_${closed.alertId}.json"), reconcile(db, "tree", listOf(alert, closed), server))
            assertEquals(alert.alertId, db.alerts().single().alertId)
        }
    }

    @Test fun confirmingAGroupOnlyClosesTheRevisionDisplayedAndQueuesConfirmation() {
        InboxDatabase(app).use { db ->
            val wiki = alert.copy(threadId = "wiki-overwrite", occurrences = 1)
            db.receiveAlert(server, wiki, 1, device)
            val displayed = InboxDatabase.AlertItem(wiki.alertId, wiki.packageId, wiki.threadId, wiki.message, wiki.createdAt, false, server, 1)
            db.receiveAlert(server, wiki.copy(occurrences = 2, lastAt = "2026-11-29T12:00:00Z"), 2, device)
            assertFalse(db.dismissAll(listOf(displayed), 3))
            assertEquals(2, db.alertBodies(server).single().occurrences)
            assertTrue(db.pendingSeen(server).isEmpty())
            assertTrue(db.dismissAll(listOf(displayed.copy(occurrences = 2)), 4))
            assertEquals(listOf(wiki.alertId to 2), db.pendingSeen(server))
            assertTrue(db.alertBodies(server).isEmpty())
        }
    }

    @Test fun preparedButUnpostedNotificationIsNotMarkedPosted() {
        InboxDatabase(app).use { db ->
            reconcile(db, "tree")
            db.prepareAlertsNotification("pending")
            assertFalse(db.alerts().single().notified)
        }
    }

    @Test fun sourceBindingComparesDecodedBodiesRatherThanJsonWhitespace() {
        InboxDatabase(app).use { db ->
            reconcile(db, "unpaired-tree")
            db.writableDatabase.execSQL("UPDATE alert_ledger SET body=?", arrayOf(" \n" + io.github.junhcha.weaver.schema.WeaverCodec.encode(alert)))
            db.receiveAlert(server, alert, 2, device)
            db.bindAlertSource("unpaired-tree", server)
            reconcile(db, "http:$server", serverId = server)
            assertEquals(alert.message, db.alerts().single().message)
        }
    }
}
