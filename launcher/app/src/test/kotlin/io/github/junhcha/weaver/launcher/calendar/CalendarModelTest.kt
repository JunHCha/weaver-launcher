package io.github.junhcha.weaver.launcher.calendar

import java.time.DayOfWeek
import java.time.LocalDate
import java.time.LocalDateTime
import java.time.YearMonth
import java.time.ZoneId
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class CalendarModelTest {
    private val seoul = ZoneId.of("Asia/Seoul")
    private val first = LocalDate.of(2026, 11, 29)

    private fun millis(text: String, zone: ZoneId = seoul) = LocalDateTime.parse(text).atZone(zone).toInstant().toEpochMilli()

    private fun event(id: Long, start: String, end: String = start, title: String = "e$id") =
        EventItem(id, title, LocalDate.parse(start), LocalDate.parse(end), true, 0, 0, 1)

    @Test
    fun `month grid is six weeks from the week that holds the first`() {
        val sunday = monthCells(YearMonth.of(2026, 12), DayOfWeek.SUNDAY)
        assertEquals(42, sunday.size)
        assertEquals(first, sunday.first())
        assertEquals(LocalDate.of(2027, 1, 9), sunday.last())
        assertEquals(LocalDate.of(2026, 11, 30), monthCells(YearMonth.of(2026, 12), DayOfWeek.MONDAY).first())
        // A month that starts on the first weekday starts the grid itself.
        assertEquals(LocalDate.of(2026, 11, 1), monthCells(YearMonth.of(2026, 11), DayOfWeek.SUNDAY).first())
    }

    @Test
    fun `all day events are read as utc days with an exclusive end`() {
        val (begin, end) = allDayMillis(LocalDate.of(2026, 12, 9), LocalDate.of(2026, 12, 11))
        assertEquals(LocalDate.of(2026, 12, 9) to LocalDate.of(2026, 12, 11), instanceDates(begin, end, true, seoul))
        // The zone of the phone must not shift them.
        assertEquals(
            LocalDate.of(2026, 12, 9) to LocalDate.of(2026, 12, 11),
            instanceDates(begin, end, true, ZoneId.of("America/Los_Angeles")),
        )
    }

    @Test
    fun `timed events use local days and an end at midnight stays on the day before`() {
        assertEquals(
            LocalDate.of(2026, 12, 9) to LocalDate.of(2026, 12, 9),
            instanceDates(millis("2026-12-09T22:00"), millis("2026-12-10T00:00"), false, seoul),
        )
        assertEquals(
            LocalDate.of(2026, 12, 9) to LocalDate.of(2026, 12, 10),
            instanceDates(millis("2026-12-09T22:00"), millis("2026-12-10T00:30"), false, seoul),
        )
        val instant = millis("2026-12-09T08:00")
        assertEquals(LocalDate.of(2026, 12, 9) to LocalDate.of(2026, 12, 9), instanceDates(instant, instant, false, seoul))
    }

    @Test
    fun `moving a timed event keeps its clock times`() {
        val begin = millis("2026-12-09T14:00")
        val end = millis("2026-12-09T15:30")
        val (b, e) = movedTimes(begin, end, LocalDate.of(2026, 12, 14), LocalDate.of(2026, 12, 15), seoul)
        assertEquals(millis("2026-12-14T14:00"), b)
        assertEquals(millis("2026-12-15T15:30"), e)
    }

    @Test
    fun `moving keeps an end at midnight and never ends before it starts`() {
        val (b, e) = movedTimes(millis("2026-12-09T22:00"), millis("2026-12-10T00:00"), LocalDate.of(2026, 12, 20), LocalDate.of(2026, 12, 20), seoul)
        assertEquals(millis("2026-12-20T22:00"), b)
        assertEquals(millis("2026-12-21T00:00"), e)
    }

    @Test
    fun `events stack into lanes, earlier and longer first`() {
        val layout = layoutMonth(
            listOf(event(1, "2026-12-09"), event(2, "2026-12-08", "2026-12-10"), event(3, "2026-12-10")),
            first, lanes = 3,
        )
        val byId = layout.runs.associateBy { it.event.eventId }
        assertEquals(0, byId.getValue(2).lane)
        assertEquals(1, byId.getValue(1).lane)
        assertEquals(1, byId.getValue(3).lane)
        assertEquals(2 to 4, byId.getValue(2).let { it.colStart to it.colEnd })
        assertTrue(layout.hidden.all { it == 0 })
    }

    @Test
    fun `an event across weeks is cut per week and keeps its lane`() {
        val layout = layoutMonth(listOf(event(1, "2026-12-11", "2026-12-14")), first, lanes = 3)
        assertEquals(2, layout.runs.size)
        val (a, b) = layout.runs
        assertEquals(listOf(1, 5, 6), listOf(a.row, a.colStart, a.colEnd))
        assertTrue(a.head)
        assertFalse(a.tail)
        assertEquals(listOf(2, 0, 1), listOf(b.row, b.colStart, b.colEnd))
        assertFalse(b.head)
        assertTrue(b.tail)
        assertEquals(a.lane, b.lane)
    }

    @Test
    fun `events that start before or end after the grid are clipped without a rounded end`() {
        val layout = layoutMonth(listOf(event(1, "2026-11-20", "2026-11-30"), event(2, "2027-01-09", "2027-01-20")), first, lanes = 3)
        val early = layout.runs.first { it.event.eventId == 1L }
        assertEquals(listOf(0, 0, 1), listOf(early.row, early.colStart, early.colEnd))
        assertFalse(early.head)
        assertTrue(early.tail)
        val late = layout.runs.first { it.event.eventId == 2L }
        assertEquals(listOf(5, 6, 6), listOf(late.row, late.colStart, late.colEnd))
        assertTrue(late.head)
        assertFalse(late.tail)
        assertTrue(layoutMonth(listOf(event(3, "2026-10-01")), first, 3).runs.isEmpty())
    }

    @Test
    fun `events past the lane limit are counted per day instead of drawn`() {
        val day = "2026-12-09"
        val layout = layoutMonth((1L..5L).map { event(it, day) }, first, lanes = 3)
        assertEquals(3, layout.runs.size)
        assertEquals(2, layout.hidden[10])
        assertEquals(2, layout.hidden.sum())
    }

    @Test
    fun `calendars sharing a color are told apart, and shown ones choose first`() {
        val blue = 0xFF4285F4.toInt()
        val hidden = CalendarInfo(1, "Old", "a", false, blue, visible = false)
        val shown = List(9) { CalendarInfo(2L + it, "c$it", "b", false, blue) }
        val colors = calendarColors(listOf(hidden) + shown)
        assertEquals(10, colors.values.toSet().size)
        assertEquals(0xFF3B78C2.toInt(), colors[2L])
        assertEquals(11, calendarColors(shown + hidden + CalendarInfo(20, "x", "c", false, blue)).size)
    }

    @Test
    fun `a month takes only the weeks it reaches into`() {
        assertEquals(5, monthWeeks(YearMonth.of(2026, 12), DayOfWeek.SUNDAY))
        assertEquals(4, monthWeeks(YearMonth.of(2026, 2), DayOfWeek.SUNDAY))
        assertEquals(6, monthWeeks(YearMonth.of(2026, 8), DayOfWeek.SUNDAY))
        for (month in 1..12) for (first in listOf(DayOfWeek.SUNDAY, DayOfWeek.MONDAY)) {
            val ym = YearMonth.of(2027, month)
            val cells = monthCells(ym, first)
            assertEquals(cells.indexOf(ym.atEndOfMonth()) / 7 + 1, monthWeeks(ym, first))
        }
    }
}
