package io.github.junhcha.weaver.launcher.notices

import android.app.Notification
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.UserManager
import android.provider.Settings
import android.service.notification.NotificationListenerService
import android.service.notification.StatusBarNotification
import android.util.Log
import androidx.core.app.NotificationManagerCompat

/** What the launcher needs to show how many notifications wait. Tests swap in a fake. */
interface NoticeSource {
    fun hasAccess(): Boolean

    /** Opens the phone's setting for it: only the person can turn this access on, and only there. */
    fun askAccess()

    /** Calls [listener] on the main thread whenever [counts] may have changed. */
    fun start(listener: () -> Unit)

    /** The launcher left the screen. */
    fun pause()

    /** How many notifications wait for each app, or what the app itself says is unread. Not for the main thread. */
    fun counts(): Map<NoticeOwner, Int>
}

class NoticeRepository(private val context: Context) : NoticeSource {
    private val handler = Handler(Looper.getMainLooper())
    private var listener: (() -> Unit)? = null
    private var pending = false
    private val nudge = Runnable {
        pending = false
        listener?.invoke()
    }

    private val own = OwnCounts(context)
    private val service = ComponentName(context, NoticeListener::class.java)

    override fun hasAccess(): Boolean = context.packageName in NotificationManagerCompat.getEnabledListenerPackages(context)

    override fun askAccess() {
        val direct = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            Intent(Settings.ACTION_NOTIFICATION_LISTENER_DETAIL_SETTINGS).putExtra(
                Settings.EXTRA_NOTIFICATION_LISTENER_COMPONENT_NAME,
                service.flattenToString(),
            )
        } else {
            null
        }
        // Not every phone has the page for a single app, but all have the list.
        for (intent in listOfNotNull(direct, Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS))) {
            try {
                context.startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                return
            } catch (_: Exception) {
            }
        }
    }

    override fun start(listener: () -> Unit) {
        this.listener = listener
        NoticeListener.changed = ::settle
        own.start(handler, ::settle)
        // The phone can leave the service unbound after an update of the app.
        if (NoticeListener.current == null && hasAccess()) {
            try {
                NotificationListenerService.requestRebind(service)
            } catch (_: Exception) {
            }
        }
        listener()
    }

    /** Notifications come in bursts, and a download renews its own many times a second. */
    private fun settle() {
        if (pending) return
        pending = true
        handler.postDelayed(nudge, SETTLE_MS)
    }

    override fun pause() {
        handler.removeCallbacks(nudge)
        pending = false
        listener = null
        NoticeListener.changed = null
        own.stop()
    }

    override fun counts(): Map<NoticeOwner, Int> {
        val notices = countNotices(NoticeListener.current?.notices().orEmpty())
        val reported = own.read()
        // Counts only, and only while someone looks: adb shell setprop log.tag.WeaverNotices DEBUG
        if (Log.isLoggable(TAG, Log.DEBUG)) {
            (notices.keys + reported.keys).forEach { Log.d(TAG, "${it.packageName} own=${reported[it]} notifications=${notices[it]}") }
        }
        return mergeCounts(notices, reported)
    }

    private companion object {
        const val TAG = "WeaverNotices"
        const val SETTLE_MS = 200L
    }
}

/**
 * Android's way to let an app see the notifications on the phone. It only passes on that something changed; the
 * launcher reads and counts them while it is on screen, and nothing of them is stored or leaves the phone.
 */
class NoticeListener : NotificationListenerService() {
    override fun onListenerConnected() {
        current = this
        changed?.invoke()
    }

    override fun onListenerDisconnected() = gone()

    override fun onDestroy() {
        gone()
        super.onDestroy()
    }

    override fun onNotificationPosted(sbn: StatusBarNotification?) {
        changed?.invoke()
    }

    override fun onNotificationRemoved(sbn: StatusBarNotification?) {
        changed?.invoke()
    }

    override fun onNotificationRankingUpdate(rankingMap: RankingMap?) {
        changed?.invoke()
    }

    private fun gone() {
        if (current === this) current = null
        changed?.invoke()
    }

    fun notices(): List<Notice> {
        val users = getSystemService(UserManager::class.java)
        val active = try {
            activeNotifications.orEmpty()
        } catch (_: Exception) {
            // Access was taken back a moment ago.
            return emptyList()
        }
        val ranks = currentRanking
        val rank = Ranking()
        return active.map { sbn ->
            val notification = sbn.notification
            val extras = notification.extras
            fun has(key: String) = !extras?.getCharSequence(key).isNullOrBlank()
            Notice(
                owner = NoticeOwner(sbn.packageName, users.getSerialNumberForUser(sbn.user)),
                number = notification.number,
                badge = ranks?.getRanking(sbn.key, rank) != true || rank.canShowBadge(),
                ongoing = sbn.isOngoing,
                summary = notification.flags and Notification.FLAG_GROUP_SUMMARY != 0,
                blank = !has(Notification.EXTRA_TITLE) && !has(Notification.EXTRA_TEXT),
            )
        }
    }

    internal companion object {
        /** The running service: the phone starts and stops it, in this same process, as the access is given and taken. */
        @Volatile
        var current: NoticeListener? = null
            private set

        /** Set while the launcher is on screen. */
        var changed: (() -> Unit)? = null
    }
}
