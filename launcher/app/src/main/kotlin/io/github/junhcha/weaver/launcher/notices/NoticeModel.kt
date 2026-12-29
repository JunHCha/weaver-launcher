package io.github.junhcha.weaver.launcher.notices

import io.github.junhcha.weaver.launcher.apps.AppEntry

/** What counting needs to know of one notification. What it says is never kept. */
data class Notice(
    val owner: NoticeOwner,
    /** How many things it stands for, as the app says: 0 when it does not. */
    val number: Int = 0,
    /** The phone's own badge setting for this app and channel. */
    val badge: Boolean = true,
    /** Runs until its work is done, such as music or a download. */
    val ongoing: Boolean = false,
    /** The header over a group: the notifications under it are counted, not this. */
    val summary: Boolean = false,
    /** Neither a title nor a text, so there is nothing in it to read. */
    val blank: Boolean = false,
)

/** An app of one user of the phone: a second copy of an app has the same package but another user. */
data class NoticeOwner(val packageName: String, val userSerial: Long)

/**
 * How many notifications wait for each app. Which ones count follows Android's own launcher. Many apps put all that is
 * unread on each notification, so the numbers on them are not added up: the largest stands for the app.
 */
fun countNotices(notices: List<Notice>): Map<NoticeOwner, Int> = notices
    .filter { it.badge && !it.ongoing && !it.summary && !it.blank }
    .groupBy { it.owner }
    .mapValues { (_, those) -> maxOf(those.size, those.maxOf { it.number }) }

/**
 * One count for each app: the one it reports itself where there is one, since only the app knows what is still unread,
 * and otherwise its notifications. An app that reports nothing left can still have notifications of another kind up.
 */
fun mergeCounts(notices: Map<NoticeOwner, Int>, own: Map<NoticeOwner, Int>): Map<NoticeOwner, Int> = notices + own.filterValues { it > 0 }

/** An app with notifications waiting. */
data class Waiting(val app: AppEntry, val count: Int)

/** The apps behind [counts], the most first. Those without an icon to open, such as parts of the system, stay out. */
fun waitingApps(apps: List<AppEntry>, counts: Map<NoticeOwner, Int>): List<Waiting> {
    if (counts.isEmpty()) return emptyList()
    val byOwner = HashMap<NoticeOwner, AppEntry>()
    for (app in apps) byOwner.putIfAbsent(NoticeOwner(app.packageName, app.userSerial), app)
    return counts.mapNotNull { (owner, count) -> byOwner[owner]?.let { Waiting(it, count) } }
        .sortedWith(compareByDescending<Waiting> { it.count }.thenBy(String.CASE_INSENSITIVE_ORDER) { it.app.label }.thenBy { it.app.key })
}
