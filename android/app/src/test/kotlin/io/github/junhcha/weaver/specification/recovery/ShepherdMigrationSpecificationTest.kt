/**
 * Migrating an existing shepherd database retains activation, reminders, and
 * pending or completed calls while adding a private attempt journal.
 */
package io.github.junhcha.weaver.shepherd.autoshare

import android.Manifest
import android.app.Application
import android.app.NotificationManager
import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import androidx.test.core.app.ApplicationProvider
import androidx.work.Configuration
import androidx.work.ExistingWorkPolicy
import androidx.work.WorkManager
import androidx.work.testing.SynchronousExecutor
import androidx.work.testing.WorkManagerTestInitHelper
import io.github.junhcha.weaver.shepherd.CallStatus
import io.github.junhcha.weaver.shepherd.PendingCall
import io.github.junhcha.weaver.shepherd.RecordingMetadata
import io.github.junhcha.weaver.shepherd.ShepherdDatabase
import io.github.junhcha.weaver.shepherd.ShepherdRuntime
import java.time.ZoneId
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class ShepherdMigrationSpecificationTest {
    private lateinit var app: Application
    @Before fun setup() {
        app = ApplicationProvider.getApplicationContext()
        app.deleteDatabase("shepherd.sqlite3")
    }

    @Test fun versionOneDatabaseUpgradesKeepingEverythingAndAddingTheAttemptLog() {
        val v1 = object : SQLiteOpenHelper(app, "shepherd.sqlite3", null, 1) {
            override fun onCreate(db: SQLiteDatabase) {
                db.execSQL("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                db.execSQL("""CREATE TABLE calls (id TEXT PRIMARY KEY, name TEXT NOT NULL, size INTEGER NOT NULL,
                    modified INTEGER NOT NULL, stable_since INTEGER NOT NULL, zone TEXT NOT NULL,
                    counterpart TEXT, occurred_at TEXT, state TEXT NOT NULL)""")
            }
            override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) = Unit
        }
        v1.writableDatabase.apply {
            execSQL("INSERT INTO settings VALUES ('activated_at','1000'),('notified_ids','a'),('reminded_day','2026-11-08')")
            execSQL("INSERT INTO calls VALUES ('u1','통화 홍길동_261110_111103.m4a',10,1,2,'UTC',NULL,NULL,'UNSHARED')")
            execSQL("INSERT INTO calls VALUES ('u2','통화 임꺽정_261109_101010.m4a',10,1,2,'UTC',NULL,NULL,'PROCESSED')")
            close()
        }
        ShepherdDatabase(app).use { db ->
            assertEquals(1_000L, db.activatedAt())
            assertEquals("a", db.setting("notified_ids"))
            assertEquals("2026-11-08", db.setting("reminded_day"))
            assertEquals(CallStatus.UNSHARED, db.pendingCalls().single().status)
            assertEquals(CallStatus.PROCESSED, db.calls().single { it.id == "u2" }.status)
            assertNull(db.lastAutoShare())
            assertEquals(AutoShareOutcome.FAILED, run { db.recordAutoShareFailure("u1", AutoStep.PICK_APP, AutoError.APP_NOT_IN_SHEET, 5); db.autoShareAttempt("u1")!!.outcome })
            val columns = db.readableDatabase.rawQuery("PRAGMA table_info(auto_share_attempts)", null).use { c ->
                buildSet { while (c.moveToNext()) add(c.getString(1)) }
            }
            // Only identifiers, counters and enum names: no screen text, script text or contact names.
            assertEquals(setOf("call_id", "attempts", "last_step", "error_type", "outcome", "updated_at"), columns)
        }
    }
}
