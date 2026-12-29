package io.github.junhcha.weaver.launcher.notices

import android.content.ContentProvider
import android.content.ContentValues
import android.content.Context
import android.database.Cursor
import android.database.MatrixCursor
import android.net.Uri
import android.os.Handler
import android.os.Looper
import androidx.core.net.toUri
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

/** Stands in for the place where Samsung phones keep the counts. */
class FakeStore : ContentProvider() {
    val rows = mutableListOf<Triple<String, String, Int>>()

    override fun onCreate() = true
    override fun query(uri: Uri, projection: Array<String>?, selection: String?, args: Array<String>?, order: String?): Cursor {
        val names = projection ?: arrayOf("package", "class", "badgecount")
        return MatrixCursor(names).apply {
            rows.forEach { row -> addRow(names.map { mapOf("package" to row.first, "class" to row.second, "badgecount" to row.third)[it] }) }
        }
    }

    override fun getType(uri: Uri): String? = null
    override fun insert(uri: Uri, values: ContentValues?): Uri? = null
    override fun delete(uri: Uri, selection: String?, args: Array<String>?) = 0
    override fun update(uri: Uri, values: ContentValues?, selection: String?, args: Array<String>?) = 0
}

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class OwnCountsTest {
    private val context: Context = ApplicationProvider.getApplicationContext()
    private val counts = OwnCounts(context)

    @Test
    fun `reads one count for each app`() {
        val store = Robolectric.setupContentProvider(FakeStore::class.java, "com.sec.badge")
        store.rows += Triple("chat", "chat.Main", 12)
        store.rows += Triple("mail", "mail.Old", 0)
        store.rows += Triple("mail", "mail.Main", 4)
        store.rows += Triple("news", "news.Main", 0)
        assertEquals(mapOf("chat" to 12, "mail" to 4, "news" to 0), counts.read().mapKeys { it.key.packageName })
    }

    @Test
    fun `tells of a change only while it is asked to`() {
        Robolectric.setupContentProvider(FakeStore::class.java, "com.sec.badge")
        var told = 0
        fun change() {
            context.contentResolver.notifyChange("content://com.sec.badge/apps/3".toUri(), null)
            shadowOf(Looper.getMainLooper()).idle()
        }
        counts.start(Handler(Looper.getMainLooper())) { told++ }
        change()
        assertEquals(1, told)
        counts.stop()
        change()
        assertEquals(1, told)
    }

    @Test
    fun `a phone without that place has no counts`() {
        counts.start(Handler(Looper.getMainLooper())) {}
        assertEquals(emptyMap<NoticeOwner, Int>(), counts.read())
        counts.stop()
    }
}
