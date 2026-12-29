package io.github.junhcha.weaver.launcher.calendar

import java.time.DayOfWeek
import java.time.Duration
import java.time.Instant
import java.time.LocalDate
import java.time.YearMonth
import java.time.ZoneId
import java.time.ZoneOffset
import java.time.temporal.ChronoUnit
import java.time.temporal.TemporalAdjusters

/** [color] is the one the phone's calendar app uses. [writable] calendars can take new events. */
data class CalendarInfo(
    val id: Long,
    val name: String,
    val account: String,
    val primary: Boolean,
    val color: Int = 0,
    val visible: Boolean = true,
    val writable: Boolean = true,
)

/** The colors a calendar can have here. Orange is left out: it marks today and highlighted events. */
val CALENDAR_COLORS = listOf(
    0xFF3B78C2, 0xFF3F9A5B, 0xFF8A5CC4, 0xFFD0455A, 0xFFC9A227,
    0xFF1F9AA0, 0xFFD06AA8, 0xFF8A9A3B, 0xFF94705A, 0xFF6F7780,
).map { it.toInt() }

/**
 * One color per calendar. Phones often give several accounts the same color, so each calendar takes the
 * free color nearest to its own; only past ten calendars do colors repeat. Shown calendars choose first.
 */
fun calendarColors(calendars: List<CalendarInfo>): Map<Long, Int> {
    val free = ArrayList<Int>()
    return calendars.sortedWith(compareByDescending<CalendarInfo> { it.visible }.thenBy { it.id }).associate { c ->
        if (free.isEmpty()) free += CALENDAR_COLORS
        val pick = free.minBy { distance(it, c.color) }
        free -= pick
        c.id to pick
    }
}

private fun distance(a: Int, b: Int): Int = listOf(16, 8, 0).sumOf { shift ->
    val d = (a shr shift and 0xFF) - (b shr shift and 0xFF)
    d * d
}

/** One occurrence of an event, already reduced to the days it covers. */
data class EventItem(
    val eventId: Long,
    val title: String,
    val start: LocalDate,
    val end: LocalDate,
    val allDay: Boolean,
    val beginMillis: Long,
    val endMillis: Long,
    val calendarId: Long,
    val recurring: Boolean = false,
    val editable: Boolean = true,
    val hot: Boolean = false,
)

const val GRID_DAYS = 42

/** The six weeks shown for [month], starting on [firstDay]. */
fun monthCells(month: YearMonth, firstDay: DayOfWeek): List<LocalDate> {
    val start = month.atDay(1).with(TemporalAdjusters.previousOrSame(firstDay))
    return List(GRID_DAYS) { start.plusDays(it.toLong()) }
}

/** How many of those weeks [month] itself reaches into: four to six. */
fun monthWeeks(month: YearMonth, firstDay: DayOfWeek): Int {
    val lead = (month.atDay(1).dayOfWeek.value - firstDay.value + 7) % 7
    return (lead + month.lengthOfMonth() + 6) / 7
}

/**
 * First and last day an occurrence touches. All-day events are stored as UTC midnights with an
 * exclusive end, timed events are read in [zone]. An end exactly at midnight belongs to the day before.
 */
fun instanceDates(beginMillis: Long, endMillis: Long, allDay: Boolean, zone: ZoneId): Pair<LocalDate, LocalDate> {
    val z = if (allDay) ZoneOffset.UTC else zone
    val start = Instant.ofEpochMilli(beginMillis).atZone(z).toLocalDate()
    val lastMoment = if (endMillis > beginMillis) endMillis - 1 else beginMillis
    val end = Instant.ofEpochMilli(lastMoment).atZone(z).toLocalDate()
    return start to if (end.isBefore(start)) start else end
}

/** Storage times for an all-day event covering [start]..[end] inclusive. */
fun allDayMillis(start: LocalDate, end: LocalDate): Pair<Long, Long> =
    start.atStartOfDay(ZoneOffset.UTC).toInstant().toEpochMilli() to
        end.plusDays(1).atStartOfDay(ZoneOffset.UTC).toInstant().toEpochMilli()

/**
 * New begin and end for a timed event moved to [newStart]..[newEnd], keeping its clock times.
 * If the result would not run forward, the original length is kept instead.
 */
fun movedTimes(beginMillis: Long, endMillis: Long, newStart: LocalDate, newEnd: LocalDate, zone: ZoneId): Pair<Long, Long> {
    val begin = Instant.ofEpochMilli(beginMillis).atZone(zone)
    val end = Instant.ofEpochMilli(endMillis).atZone(zone)
    val shownEnd = instanceDates(beginMillis, endMillis, false, zone).second
    val spill = ChronoUnit.DAYS.between(shownEnd, end.toLocalDate())
    val newBegin = newStart.atTime(begin.toLocalTime()).atZone(zone).toInstant()
    var newFinish = newEnd.plusDays(spill).atTime(end.toLocalTime()).atZone(zone).toInstant()
    if (!newFinish.isAfter(newBegin)) newFinish = newBegin.plus(Duration.ofMillis(endMillis - beginMillis))
    return newBegin.toEpochMilli() to newFinish.toEpochMilli()
}

/** A stretch of one event inside one week row. Columns are inclusive. */
data class BarRun(
    val event: EventItem,
    val row: Int,
    val colStart: Int,
    val colEnd: Int,
    val lane: Int,
    val head: Boolean,
    val tail: Boolean,
)

data class MonthLayout(val runs: List<BarRun>, val hidden: List<Int>)

/**
 * Stacks events into lanes across the grid that starts at [first]. Earlier and longer events take the
 * upper lanes, and an event keeps its lane from week to week. Events past [lanes] are only counted.
 */
fun layoutMonth(events: List<EventItem>, first: LocalDate, lanes: Int): MonthLayout {
    val taken = Array(GRID_DAYS) { ArrayList<Boolean>() }
    val hidden = IntArray(GRID_DAYS)
    val runs = ArrayList<BarRun>()
    val ordered = events.sortedWith(
        compareBy<EventItem> { it.start }.thenByDescending { it.end }.thenBy { it.title }.thenBy { it.eventId },
    )
    for (ev in ordered) {
        val rawA = ChronoUnit.DAYS.between(first, ev.start)
        val rawZ = ChronoUnit.DAYS.between(first, ev.end)
        if (rawZ < 0 || rawA > GRID_DAYS - 1) continue
        val a = rawA.coerceAtLeast(0).toInt()
        val z = rawZ.coerceAtMost((GRID_DAYS - 1).toLong()).toInt()
        var lane = 0
        while ((a..z).any { taken[it].getOrElse(lane) { false } }) lane++
        for (day in a..z) {
            while (taken[day].size <= lane) taken[day].add(false)
            taken[day][lane] = true
        }
        if (lane >= lanes) {
            for (day in a..z) hidden[day]++
            continue
        }
        var day = a
        while (day <= z) {
            val row = day / 7
            val last = minOf(z, row * 7 + 6)
            runs += BarRun(ev, row, day % 7, last % 7, lane, head = day.toLong() == rawA, tail = last.toLong() == rawZ)
            day = last + 1
        }
    }
    return MonthLayout(runs, hidden.toList())
}
