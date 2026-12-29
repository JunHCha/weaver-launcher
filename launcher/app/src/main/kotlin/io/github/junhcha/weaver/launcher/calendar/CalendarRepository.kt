package io.github.junhcha.weaver.launcher.calendar

import android.Manifest
import android.content.ContentUris
import android.content.ContentValues
import android.content.Context
import android.content.pm.PackageManager
import android.database.ContentObserver
import android.os.Handler
import android.os.Looper
import android.provider.CalendarContract
import android.provider.CalendarContract.Calendars
import android.provider.CalendarContract.Events
import android.provider.CalendarContract.Instances
import java.time.LocalDate
import java.time.ZoneId

/** What the launcher needs from the phone's calendar. Tests swap in a fake. */
interface CalendarSource {
    fun hasPermission(): Boolean
    fun onChange(listener: () -> Unit)
    fun stop()
    fun calendars(): List<CalendarInfo>
    fun events(from: LocalDate, to: LocalDate, hot: Set<Long>): List<EventItem>
    fun insert(calendarId: Long, title: String, start: LocalDate, end: LocalDate): Long?
    fun update(event: EventItem, title: String, start: LocalDate, end: LocalDate): Boolean
    fun delete(eventId: Long): Boolean
}

/** Reads and writes the phone's own calendar store, the same one the calendar app shows. */
class CalendarRepository(private val context: Context) : CalendarSource {
    private val zone: ZoneId get() = ZoneId.systemDefault()

    private val resolver get() = context.contentResolver
    private var observer: ContentObserver? = null

    override fun hasPermission(): Boolean = PERMISSIONS.all {
        context.checkSelfPermission(it) == PackageManager.PERMISSION_GRANTED
    }

    override fun onChange(listener: () -> Unit) {
        stop()
        val o = object : ContentObserver(Handler(Looper.getMainLooper())) {
            override fun onChange(selfChange: Boolean) = listener()
        }
        try {
            resolver.registerContentObserver(CalendarContract.CONTENT_URI, true, o)
            observer = o
        } catch (_: SecurityException) {
        }
    }

    override fun stop() {
        observer?.let(resolver::unregisterContentObserver)
        observer = null
    }

    /** Every calendar on the phone, including read-only ones such as holidays. */
    override fun calendars(): List<CalendarInfo> {
        val out = ArrayList<CalendarInfo>()
        val projection = arrayOf(
            Calendars._ID, Calendars.CALENDAR_DISPLAY_NAME, Calendars.ACCOUNT_NAME, Calendars.IS_PRIMARY,
            Calendars.CALENDAR_COLOR, Calendars.VISIBLE, Calendars.CALENDAR_ACCESS_LEVEL,
        )
        try {
            resolver.query(Calendars.CONTENT_URI, projection, null, null, Calendars.CALENDAR_DISPLAY_NAME)?.use { c ->
                while (c.moveToNext()) {
                    out += CalendarInfo(
                        id = c.getLong(0),
                        name = c.getString(1).orEmpty().ifEmpty { "Calendar" },
                        account = c.getString(2).orEmpty(),
                        primary = c.getInt(3) == 1,
                        color = c.getInt(4),
                        visible = c.getInt(5) == 1,
                        writable = c.getInt(6) >= Calendars.CAL_ACCESS_CONTRIBUTOR,
                    )
                }
            }
        } catch (_: SecurityException) {
        }
        return out
    }

    /** Every occurrence that touches [from]..[to], from visible calendars. */
    override fun events(from: LocalDate, to: LocalDate, hot: Set<Long>): List<EventItem> {
        val zone = zone
        val out = ArrayList<EventItem>()
        val begin = from.minusDays(1).atStartOfDay(zone).toInstant().toEpochMilli()
        val end = to.plusDays(2).atStartOfDay(zone).toInstant().toEpochMilli()
        val uri = Instances.CONTENT_URI.buildUpon().also {
            ContentUris.appendId(it, begin)
            ContentUris.appendId(it, end)
        }.build()
        val projection = arrayOf(
            Instances.EVENT_ID, Instances.TITLE, Instances.BEGIN, Instances.END, Instances.ALL_DAY,
            Instances.CALENDAR_ID, Instances.RRULE, Instances.RDATE, Instances.CALENDAR_ACCESS_LEVEL,
        )
        try {
            resolver.query(uri, projection, "${Instances.VISIBLE} = 1", null, Instances.BEGIN)?.use { c ->
                while (c.moveToNext()) {
                    val id = c.getLong(0)
                    val b = c.getLong(2)
                    val e = c.getLong(3)
                    val allDay = c.getInt(4) == 1
                    val (start, last) = instanceDates(b, e, allDay, zone)
                    if (last.isBefore(from) || start.isAfter(to)) continue
                    out += EventItem(
                        eventId = id,
                        title = c.getString(1).orEmpty().ifEmpty { "(No title)" },
                        start = start,
                        end = last,
                        allDay = allDay,
                        beginMillis = b,
                        endMillis = e,
                        calendarId = c.getLong(5),
                        recurring = !c.getString(6).isNullOrEmpty() || !c.getString(7).isNullOrEmpty(),
                        editable = c.getInt(8) >= Calendars.CAL_ACCESS_CONTRIBUTOR,
                        hot = id in hot,
                    )
                }
            }
        } catch (_: SecurityException) {
        }
        return out
    }

    /** Adds an all-day event and returns its id, or null when the calendar refused it. */
    override fun insert(calendarId: Long, title: String, start: LocalDate, end: LocalDate): Long? {
        val (dtStart, dtEnd) = allDayMillis(start, end)
        val values = ContentValues().apply {
            put(Events.CALENDAR_ID, calendarId)
            put(Events.TITLE, title)
            put(Events.DTSTART, dtStart)
            put(Events.DTEND, dtEnd)
            put(Events.ALL_DAY, 1)
            put(Events.EVENT_TIMEZONE, "UTC")
        }
        return try {
            resolver.insert(Events.CONTENT_URI, values)?.let(ContentUris::parseId)
        } catch (_: Exception) {
            null
        }
    }

    /** Renames [event] and, unless it repeats, moves it to [start]..[end]. Timed events keep their clock times. */
    override fun update(event: EventItem, title: String, start: LocalDate, end: LocalDate): Boolean {
        val values = ContentValues().apply { put(Events.TITLE, title) }
        if (!event.recurring && (start != event.start || end != event.end)) {
            val (dtStart, dtEnd) = if (event.allDay) allDayMillis(start, end) else movedTimes(event.beginMillis, event.endMillis, start, end, zone)
            values.put(Events.DTSTART, dtStart)
            values.put(Events.DTEND, dtEnd)
        }
        return try {
            resolver.update(ContentUris.withAppendedId(Events.CONTENT_URI, event.eventId), values, null, null) > 0
        } catch (_: Exception) {
            false
        }
    }

    override fun delete(eventId: Long): Boolean = try {
        resolver.delete(ContentUris.withAppendedId(Events.CONTENT_URI, eventId), null, null) > 0
    } catch (_: Exception) {
        false
    }

    companion object {
        val PERMISSIONS = arrayOf(Manifest.permission.READ_CALENDAR, Manifest.permission.WRITE_CALENDAR)
    }
}
