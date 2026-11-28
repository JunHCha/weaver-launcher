/**
 * Existing inbox databases upgrade without losing unread, dismissed, posted,
 * review or receipt history. Opening the migrated store again preserves it,
 * and upgrading never fabricates an HTTP receipt for a different device.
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
class InboxMigrationSpecificationTest {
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
        InboxDatabase(app).use { db ->
            assertEquals(alert.message, db.alerts().single().message)
            assertTrue(db.alerts().single().notified)
            assertEquals("kept-review", db.reviews().single().packageId)
        }
    }

    @Test fun v4ReceiptHistoryAndClosedBodySurviveV5UpgradeWithoutInventingHttpReceipt() {
        android.database.sqlite.SQLiteDatabase.openOrCreateDatabase(File(app.filesDir, "inbox.sqlite3"), null).use { old ->
            val schema = javaClass.classLoader!!.getResource("inbox-v4.sql")!!.readText().lineSequence().filterNot { it.startsWith("--") }.joinToString("\n")
            schema.split(";").filter { it.isNotBlank() }.forEach { old.execSQL(it) }
            old.execSQL("INSERT INTO settings VALUES('alert_server', ?)", arrayOf(server))
            old.execSQL("INSERT INTO alert_ledger VALUES(?, ?, ?, 1, 1, 2, 3)",
                arrayOf(server, alert.alertId, io.github.junhcha.weaver.schema.WeaverCodec.encode(alert)))
            old.execSQL("INSERT INTO alert_receipts VALUES(?, ?, ?)", arrayOf(server, device, alert.alertId))
        }
        InboxDatabase(app).use { db ->
            assertTrue(db.alerts().isEmpty())
            assertTrue(db.pendingAlertAcks(server, "new-device").isEmpty())
            db.receiveAlert(server, alert, 4, "new-device")
            assertEquals(listOf(alert.alertId), db.pendingAlertAcks(server, "new-device"))
            assertTrue(db.pendingAlertAcks(server, device).isEmpty())
            assertFalse(db.dismiss(alert.alertId, 5, server))
        }
    }
}
