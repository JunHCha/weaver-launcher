package io.github.junhcha.weaver.launcher.apps

import java.text.Normalizer

/** One launchable activity. Only plain values, so list logic stays testable off-device. */
data class AppEntry(
    val key: String,
    val label: String,
    val packageName: String,
    val className: String,
    val userSerial: Long,
    val removable: Boolean = true,
)

fun appKey(packageName: String, className: String, userSerial: Long) = "$packageName/$className#$userSerial"

private const val HANGUL_INITIALS = "ㄱㄱㄴㄷㄷㄹㅁㅂㅂㅅㅅㅇㅈㅈㅊㅋㅌㅍㅎ"
private const val HANGUL_ORDER = "ㄱㄴㄷㄹㅁㅂㅅㅇㅈㅊㅋㅌㅍㅎ"
private const val OTHER = "#"

/** Edge-index letter for a label: A-Z, a Hangul initial consonant, or # for everything else. */
fun sectionOf(label: String): String {
    val first = label.trim().firstOrNull() ?: return OTHER
    if (first in '\uAC00'..'\uD7A3') return HANGUL_INITIALS[(first - '\uAC00') / 588].toString()
    if (first in HANGUL_ORDER) return first.toString()
    val base = Normalizer.normalize(first.toString(), Normalizer.Form.NFD).first()
    return if (base in 'a'..'z' || base in 'A'..'Z') base.uppercaseChar().toString() else OTHER
}

/** Latin letters first, then Hangul initials, then #. */
internal fun sectionRank(section: String): Int {
    val c = section.first()
    return when {
        c in 'A'..'Z' -> c - 'A'
        c in HANGUL_ORDER -> 100 + HANGUL_ORDER.indexOf(c)
        else -> 1000
    }
}

sealed interface ListRow {
    val id: String

    data class Header(val title: String, val section: Int) : ListRow {
        override val id get() = "h:$section:$title"
    }

    data class App(val app: AppEntry, val zone: String, val large: Boolean = false) : ListRow {
        override val id get() = "$zone:${app.key}"
    }
}

/** A stop on the edge index. [firstRow] is the position of its header in [AppList.rows]. */
data class Section(val label: String, val recent: Boolean, val firstRow: Int)

data class AppList(val rows: List<ListRow>, val sections: List<Section>, val searching: Boolean)

const val RECENT_LIMIT = 5

private fun squash(text: String) = text.lowercase().filterNot(Char::isWhitespace)

/**
 * Builds the scrollable list: RECENT (launch history without the apps on a switch), then every app by letter.
 * With a query the list is a flat result set, names that start with the query first.
 */
fun buildAppList(
    apps: List<AppEntry>,
    recent: List<String>,
    pinned: Set<String>,
    query: String,
    labelOrder: Comparator<String> = String.CASE_INSENSITIVE_ORDER,
): AppList {
    val sorted = apps.sortedWith(
        compareBy<AppEntry> { sectionRank(sectionOf(it.label)) }
            .thenComparing({ it.label }, labelOrder)
            .thenBy { it.key },
    )
    val q = squash(query)
    if (q.isNotEmpty()) {
        val hits = sorted.filter { squash(it.label).contains(q) }
            .sortedBy { if (squash(it.label).startsWith(q)) 0 else 1 }
        val title = when (hits.size) {
            0 -> "NO MATCHING APPS"
            1 -> "1 RESULT"
            else -> "${hits.size} RESULTS"
        }
        val rows = listOf<ListRow>(ListRow.Header(title, 0)) + hits.map { ListRow.App(it, "q", large = true) }
        return AppList(rows, emptyList(), searching = true)
    }

    val rows = ArrayList<ListRow>(sorted.size + 32)
    val sections = ArrayList<Section>()
    val byKey = apps.associateBy { it.key }
    val recentApps = recent.asSequence().filter { it !in pinned }.mapNotNull { byKey[it] }.take(RECENT_LIMIT).toList()
    if (recentApps.isNotEmpty()) {
        sections += Section("Recent", recent = true, firstRow = 0)
        rows += ListRow.Header("RECENT", 0)
        recentApps.forEach { rows += ListRow.App(it, "r") }
    }
    var current: String? = null
    for (app in sorted) {
        val letter = sectionOf(app.label)
        if (letter != current) {
            current = letter
            sections += Section(letter, recent = false, firstRow = rows.size)
            rows += ListRow.Header(letter, sections.lastIndex)
        }
        rows += ListRow.App(app, "a")
    }
    return AppList(rows, sections, searching = false)
}

/** The section that owns the row at [rowIndex]. */
fun sectionAt(sections: List<Section>, rowIndex: Int): Int {
    var found = 0
    sections.forEachIndexed { i, s -> if (s.firstRow <= rowIndex) found = i }
    return found
}

/** Moves [key] to the front of the launch history, capped so the stored list stays small. */
fun pushRecent(recent: List<String>, key: String, cap: Int = 40): List<String> =
    (listOf(key) + recent.filter { it != key }).take(cap)
