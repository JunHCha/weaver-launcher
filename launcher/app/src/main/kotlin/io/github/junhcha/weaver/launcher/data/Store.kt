package io.github.junhcha.weaver.launcher.data

import android.content.Context
import androidx.core.content.edit
import io.github.junhcha.weaver.launcher.dock.Dock

/** Small on-device settings: switch assignments and calendar choices. */
class Store(context: Context) {
    private val prefs = context.getSharedPreferences("weaver_launcher", Context.MODE_PRIVATE)

    init {
        // Up to 0.1.0 the launch history was kept here. Nothing shows it any more.
        if (prefs.contains("recent")) prefs.edit { remove("recent") }
    }

    var dock: Dock
        get() = Dock.decode(prefs.getString(KEY_DOCK, null))
        set(value) = prefs.edit { putString(KEY_DOCK, value.encode()) }

    /** False until the first-run defaults were written, so an emptied dock is not refilled. */
    var dockSeeded: Boolean
        get() = prefs.getBoolean(KEY_SEEDED, false)
        set(value) = prefs.edit { putBoolean(KEY_SEEDED, value) }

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

    /** How often the person was sent to the setting for the access to notifications. */
    var noticesAsked: Int
        get() = prefs.getInt(KEY_NOTICES_ASKED, 0)
        set(value) = prefs.edit { putInt(KEY_NOTICES_ASKED, value) }

    private companion object {
        const val KEY_DOCK = "dock"
        const val KEY_SEEDED = "dock_seeded"
        const val KEY_CALENDAR = "last_calendar"
        const val KEY_HOT = "hot_events"
        const val KEY_PODS_ASKED = "pods_asked"
        const val KEY_NOTICES_ASKED = "notices_asked"
    }
}
