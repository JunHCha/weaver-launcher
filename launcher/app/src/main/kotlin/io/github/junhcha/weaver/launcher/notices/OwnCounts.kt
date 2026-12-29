package io.github.junhcha.weaver.launcher.notices

import android.content.Context
import android.database.ContentObserver
import android.net.Uri
import android.os.Handler
import android.os.Process
import android.os.UserManager
import androidx.core.net.toUri

/**
 * The counts that apps report for the badge on their own icon, such as the unread chats of a messenger. Samsung phones
 * keep them in one place, which any app may read once it declares the permission. They stay until the app itself takes
 * them down, also after its notifications were swiped away. Other phones have no such place: there it is empty.
 */
class OwnCounts(private val context: Context) {
    private var observer: ContentObserver? = null

    /** Calls [changed] on the thread of [handler] when a count changes. */
    fun start(handler: Handler, changed: () -> Unit) {
        stop()
        val fresh = object : ContentObserver(handler) {
            override fun onChange(selfChange: Boolean) = changed()
        }
        try {
            context.contentResolver.registerContentObserver(STORE, true, fresh)
            observer = fresh
        } catch (_: Exception) {
            // Not a Samsung phone.
        }
    }

    fun stop() {
        observer?.let(context.contentResolver::unregisterContentObserver)
        observer = null
    }

    fun read(): Map<NoticeOwner, Int> {
        val user = context.getSystemService(UserManager::class.java).getSerialNumberForUser(Process.myUserHandle())
        val counts = HashMap<NoticeOwner, Int>()
        try {
            context.contentResolver.query(STORE, arrayOf(PACKAGE, COUNT), null, null, null)?.use { rows ->
                while (rows.moveToNext()) {
                    val owner = NoticeOwner(rows.getString(0) ?: continue, user)
                    // An app that changed the name of its first screen can leave an old row behind.
                    counts[owner] = maxOf(counts[owner] ?: 0, rows.getInt(1))
                }
            }
        } catch (_: Exception) {
            return emptyMap()
        }
        return counts
    }

    private companion object {
        val STORE: Uri = "content://com.sec.badge/apps".toUri()
        const val PACKAGE = "package"
        const val COUNT = "badgecount"
    }
}
