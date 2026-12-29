package io.github.junhcha.weaver.launcher.data

import android.content.Context
import androidx.core.content.edit
import io.github.junhcha.weaver.launcher.dock.Dock

/** Small on-device settings: switch assignments, launch history and calendar choices. */
class Store(context: Context) {
    private val prefs = context.getSharedPreferences("weaver_launcher", Context.MODE_PRIVATE)

    var dock: Dock
        get() = Dock.decode(prefs.getString(KEY_DOCK, null))
        set(value) = prefs.edit { putString(KEY_DOCK, value.encode()) }

    /** False until the first-run defaults were written, so an emptied dock is not refilled. */
    var dockSeeded: Boolean
        get() = prefs.getBoolean(KEY_SEEDED, false)
        set(value) = prefs.edit { putBoolean(KEY_SEEDED, value) }

    var recent: List<String>
        get() = prefs.getString(KEY_RECENT, null)?.split("\n")?.filter { it.isNotEmpty() }.orEmpty()
        set(value) = prefs.edit { putString(KEY_RECENT, value.joinToString("\n")) }

    /** Calendar the last event was saved to, or -1. */
    var lastCalendarId: Long
        get() = prefs.getLong(KEY_CALENDAR, -1)
        set(value) = prefs.edit { putLong(KEY_CALENDAR, value) }

    /** Events shown in orange. Kept here only; the calendar itself is not changed. */
    var hotEvents: Set<Long>
        get() = prefs.getStringSet(KEY_HOT, emptySet()).orEmpty().mapNotNull { it.toLongOrNull() }.toSet()
        set(value) = prefs.edit { putStringSet(KEY_HOT, value.map { it.toString() }.toSet()) }

    /** True once the permission for the AirPods battery was asked for, whatever the answer. */
    var podsAsked: Boolean
        get() = prefs.getBoolean(KEY_PODS_ASKED, false)
        set(value) = prefs.edit { putBoolean(KEY_PODS_ASKED, value) }

    private companion object {
        const val KEY_DOCK = "dock"
        const val KEY_SEEDED = "dock_seeded"
        const val KEY_RECENT = "recent"
        const val KEY_CALENDAR = "last_calendar"
        const val KEY_HOT = "hot_events"
        const val KEY_PODS_ASKED = "pods_asked"
    }
}
