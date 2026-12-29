package io.github.junhcha.weaver.launcher.notices

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.content.Context
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class NoticeListenerTest {
    private val context: Context = ApplicationProvider.getApplicationContext()

    private fun notification(title: String?, change: Notification.Builder.() -> Unit = {}): Notification {
        context.getSystemService(NotificationManager::class.java).createNotificationChannel(NotificationChannel("c", "c", NotificationManager.IMPORTANCE_DEFAULT))
        return Notification.Builder(context, "c").setSmallIcon(android.R.drawable.ic_dialog_info).setContentTitle(title).apply(change).build()
    }

    @Test
    fun `reads who a notification is from and what kind it is`() {
        val service = Robolectric.setupService(NoticeListener::class.java)
        val phone = shadowOf(service)
        phone.addActiveNotification("chat", 1, notification("Hello") { setNumber(4) })
        phone.addActiveNotification("chat", 2, notification("3 chats") { setGroup("g").setGroupSummary(true) })
        phone.addActiveNotification("music", 3, notification("A song") { setOngoing(true) })
        phone.addActiveNotification("empty", 4, notification(null))

        val read = service.notices().associateBy { it.owner.packageName to it.summary }
        assertEquals(4, read.getValue("chat" to false).number)
        assertEquals(true, read.getValue("music" to false).ongoing)
        assertEquals(true, read.getValue("empty" to false).blank)
        assertEquals(listOf(4), countNotices(service.notices()).values.toList())
    }
}
