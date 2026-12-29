package io.github.junhcha.weaver.launcher.notices

import io.github.junhcha.weaver.launcher.apps.AppEntry
import io.github.junhcha.weaver.launcher.apps.appKey
import org.junit.Assert.assertEquals
import org.junit.Test

class NoticeModelTest {
    private val chat = NoticeOwner("chat", 0)
    private val mail = NoticeOwner("mail", 0)

    private fun app(label: String, pkg: String = label, user: Long = 0, activity: String = "Main") = AppEntry(appKey(pkg, activity, user), label, pkg, activity, user)

    @Test
    fun `an app has as many as its notifications, or as the largest number on one of them`() {
        assertEquals(mapOf(chat to 4, mail to 2), countNotices(listOf(Notice(chat), Notice(chat, number = 4), Notice(mail, number = 1), Notice(mail))))
        // Each one carries all that is unread so far.
        assertEquals(mapOf(chat to 3), countNotices(listOf(Notice(chat, number = 1), Notice(chat, number = 2), Notice(chat, number = 3))))
    }

    @Test
    fun `what does not wait for anyone is left out`() {
        val counted = countNotices(
            listOf(
                Notice(chat, badge = false),
                Notice(chat, ongoing = true),
                Notice(chat, summary = true, number = 9),
                Notice(chat, blank = true),
            ),
        )
        assertEquals(emptyMap<NoticeOwner, Int>(), counted)
    }

    @Test
    fun `what an app says is unread goes before its notifications`() {
        val bank = NoticeOwner("bank", 0)
        val merged = mergeCounts(notices = mapOf(chat to 2, mail to 3, bank to 1), own = mapOf(chat to 12, mail to 0))
        assertEquals(mapOf(chat to 12, mail to 3, bank to 1), merged)
        // Its notifications were swiped away: the chats are still unread.
        assertEquals(mapOf(chat to 12), mergeCounts(emptyMap(), mapOf(chat to 12, mail to 0)))
    }

    @Test
    fun `apps come with the most first, then by name, and only those that can be opened`() {
        val apps = listOf(app("Zoom"), app("chat"), app("Bank"), app("mail"))
        val counts = mapOf(NoticeOwner("Zoom", 0) to 2, chat to 7, NoticeOwner("Bank", 0) to 2, NoticeOwner("android", 0) to 30)
        assertEquals(listOf("chat" to 7, "Bank" to 2, "Zoom" to 2), waitingApps(apps, counts).map { it.app.label to it.count })
    }

    @Test
    fun `a second copy of an app keeps its own count, and a second icon does not repeat it`() {
        val apps = listOf(app("chat"), app("chat copy", "chat", user = 95), app("chat settings", "chat", activity = "Settings"))
        val counts = mapOf(chat to 1, NoticeOwner("chat", 95) to 3)
        assertEquals(listOf("chat copy" to 3, "chat" to 1), waitingApps(apps, counts).map { it.app.label to it.count })
    }
}
