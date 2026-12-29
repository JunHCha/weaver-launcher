package io.github.junhcha.weaver.launcher.ui

import android.content.ContentUris
import android.content.Intent
import android.provider.CalendarContract
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.animation.core.animate
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.ime
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.requiredWidth
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.clipToBounds
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.draw.drawWithContent
import androidx.compose.ui.draw.shadow
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.graphics.drawscope.clipRect
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.input.pointer.util.VelocityTracker
import androidx.compose.ui.layout.boundsInWindow
import androidx.compose.ui.layout.onGloballyPositioned
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardCapitalization
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.em
import androidx.compose.ui.unit.sp
import io.github.junhcha.weaver.launcher.DateField
import io.github.junhcha.weaver.launcher.EditorState
import io.github.junhcha.weaver.launcher.LauncherViewModel
import io.github.junhcha.weaver.launcher.calendar.BarRun
import io.github.junhcha.weaver.launcher.calendar.CalendarRepository
import io.github.junhcha.weaver.launcher.calendar.GRID_DAYS
import io.github.junhcha.weaver.launcher.calendar.layoutMonth
import io.github.junhcha.weaver.launcher.calendar.monthWeeks
import io.github.junhcha.weaver.launcher.theme.Grotesk
import io.github.junhcha.weaver.launcher.theme.Inter
import io.github.junhcha.weaver.launcher.theme.LocalPalette
import java.time.YearMonth
import java.time.format.DateTimeFormatter
import java.time.format.TextStyle as DayStyle
import java.util.Locale
import kotlin.math.abs
import kotlin.math.max
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch

private val MonthTitle = DateTimeFormatter.ofPattern("MMMM yyyy", Locale.ENGLISH)
private val DayText = DateTimeFormatter.ofPattern("EEE, MMM d", Locale.ENGLISH)

private val CardWidth = 272.dp

/**
 * Sizes of the month in each layout. The low ones squeeze the header and the day numbers, and leave out weeks
 * that belong to the next month alone, so that two events still fit in a day.
 */
private class MonthSizes(
    val padding: PaddingValues,
    val title: Dp,
    val weekdayGap: Dp,
    val numberTop: Dp,
    /** Where the first event bar starts inside a day cell, and the pitch from one bar to the next. */
    val barTop: Dp,
    val barPitch: Dp,
    val everyWeek: Boolean,
    /** How far the event card may reach up over the header and down past the grid. */
    val cardLift: Dp,
    val cardSink: Dp,
)

private fun sizesFor(layout: HomeLayout) = when (layout) {
    HomeLayout.STACKED -> MonthSizes(PaddingValues(28.dp, 16.dp, 28.dp, 14.dp), 44.dp, 8.dp, 3.dp, 27.dp, 17.dp, false, 76.dp, 10.dp)
    HomeLayout.DESK -> MonthSizes(PaddingValues(24.dp, 8.dp, 14.dp, 14.dp), 36.dp, 2.dp, 2.dp, 25.dp, 15.dp, false, 56.dp, 10.dp)
    else -> MonthSizes(PaddingValues(28.dp, 28.dp, 16.dp, 28.dp), 44.dp, 8.dp, 5.dp, 30.dp, 17.dp, true, 0.dp, (-8).dp)
}

/** Counts month changes, so the first drawing (the unfold) can differ from the later ones. */
private class Runs {
    var count = 0
    var month: YearMonth? = null
}

/**
 * The month on the unfolded screen. It shows the phone's own calendar: event titles sit as bars in
 * the day cells, and tapping a day or a bar opens the event card right here.
 */
@Composable
fun CalendarPane(vm: LauncherViewModel, layout: HomeLayout, modifier: Modifier = Modifier) {
    val p = LocalPalette.current
    val density = LocalDensity.current
    val sizes = remember(layout) { sizesFor(layout) }
    // The fold is below the month when stacked, and right of it otherwise. The month is drawn out from there.
    val fromBelow = layout == HomeLayout.STACKED
    val permission = rememberLauncherForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) {
        vm.onCalendarPermission()
    }
    val askAccess = { permission.launch(CalendarRepository.PERMISSIONS) }

    val runs = remember { Runs() }
    if (runs.month != vm.month) {
        runs.month = vm.month
        runs.count++
    }
    // First drawing: lines run out from the hinge on the right. Month changes redraw faster, left to right.
    val unfold = runs.count == 1
    val sp = if (unfold) 1f else 0.55f
    val clock = rememberTimeline(vm.month, if (unfold) 2f else 0.85f)

    Column(modifier.padding(sizes.padding)) {
        val headFade = { if (unfold) span(clock.value, 0.45f, 0.6f) else 1f }
        Row(
            Modifier.height(sizes.title).graphicsLayer { alpha = headFade() },
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Txt(
                vm.month.format(MonthTitle),
                Modifier.padding(start = 5.dp, end = 6.dp).weight(1f),
                size = 18.sp,
                weight = FontWeight.Bold,
                family = Grotesk,
                spacing = (-0.01).em,
            )
            Box(Modifier.height(44.dp).tap { vm.goToday() }.padding(horizontal = 8.dp), contentAlignment = Alignment.Center) {
                Txt("Today", size = 13.sp, weight = FontWeight.Medium)
            }
            Box(Modifier.size(44.dp).tap { vm.shiftMonth(-1) }, contentAlignment = Alignment.Center) {
                Icon(Glyph.LEFT, Modifier.semantics { contentDescription = "Previous month" })
            }
            Box(Modifier.offset(x = 13.dp).size(44.dp).tap { vm.shiftMonth(1) }, contentAlignment = Alignment.Center) {
                Icon(Glyph.RIGHT, Modifier.semantics { contentDescription = "Next month" })
            }
        }
        Row(Modifier.padding(top = sizes.weekdayGap).height(20.dp).graphicsLayer { alpha = headFade() }) {
            repeat(7) { i ->
                val day = vm.firstDay.plus(i.toLong())
                Txt(
                    day.getDisplayName(DayStyle.NARROW, Locale.ENGLISH),
                    Modifier.weight(1f).padding(start = 11.dp),
                    size = 12.sp,
                    weight = FontWeight.Medium,
                    color = p.muted,
                )
            }
        }

        BoxWithConstraints(Modifier.weight(1f).fillMaxWidth()) {
            val gridW = maxWidth
            val gridH = maxHeight
            val colW = gridW / 7
            val weeks = if (sizes.everyWeek) GRID_DAYS / 7 else monthWeeks(vm.month, vm.firstDay)
            val rowH = gridH / weeks
            val lanes = ((rowH - sizes.barTop) / sizes.barPitch).toInt().coerceIn(1, 4)
            val cells = vm.cells
            val shown = cells.take(weeks * 7)
            val placed = remember(vm.events, cells, lanes) { layoutMonth(vm.events, cells.first(), lanes) }
            val ed = vm.editor
            val t = { clock.value }

            // The month moves with the finger while it is swiped sideways.
            var pull by remember { mutableFloatStateOf(0f) }
            Box(Modifier.fillMaxSize().clipToBounds().graphicsLayer { translationX = pull }) {
                // Chosen range, then the grid lines.
                Canvas(Modifier.fillMaxSize()) {
                    val cw = size.width / 7
                    val rh = size.height / weeks
                    if (ed != null) {
                        shown.forEachIndexed { i, day ->
                            if (!day.isBefore(ed.start) && !day.isAfter(ed.end)) {
                                drawRect(p.soft, Offset(cw * (i % 7), rh * (i / 7)), Size(cw, rh))
                            }
                        }
                    }
                    val stroke = Hair.toPx()
                    for (i in 0..weeks) {
                        val drawn = if (unfold) span(t(), 0.3f + (if (fromBelow) weeks - i else i) * 0.05f, 0.8f) else span(t(), i * 0.05f * sp, 0.7f * sp)
                        if (drawn <= 0f) continue
                        val y = (rh * i).coerceAtMost(size.height - stroke / 2)
                        if (unfold) {
                            drawLine(p.gridLine, Offset(size.width, y), Offset(size.width * (1f - drawn), y), stroke)
                        } else {
                            drawLine(p.gridLine, Offset(0f, y), Offset(size.width * drawn, y), stroke)
                        }
                    }
                    for (i in 1..6) {
                        val drawn = if (unfold) span(t(), 0.4f + (6 - i) * 0.06f, 0.7f) else span(t(), (0.2f + i * 0.05f) * sp, 0.7f * sp)
                        if (drawn <= 0f) continue
                        val (from, to) = if (unfold && fromBelow) size.height to size.height * (1f - drawn) else 0f to size.height * drawn
                        drawLine(p.gridLine, Offset(cw * i, from), Offset(cw * i, to), stroke)
                    }
                }

                // Day numbers.
                shown.forEachIndexed { i, day ->
                    val col = i % 7
                    val isToday = day == vm.today
                    val inMonth = YearMonth.from(day) == vm.month
                    Box(
                        Modifier
                            .offset(x = colW * col, y = rowH * (i / 7))
                            .size(colW, rowH)
                            .graphicsLayer { alpha = if (unfold) span(t(), 0.5f + (6 - col) * 0.06f, 0.5f) else 1f },
                    ) {
                        Box(
                            Modifier
                                .padding(start = 5.dp, top = sizes.numberTop)
                                .size(22.dp)
                                .background(if (isToday) p.accent else Color.Transparent, CircleShape),
                            contentAlignment = Alignment.Center,
                        ) {
                            Txt(
                                day.dayOfMonth.toString(),
                                size = 13.sp,
                                weight = if (isToday) FontWeight.Bold else FontWeight.Medium,
                                color = if (isToday) p.onAccent else if (inMonth) p.ink else p.muted,
                                family = Grotesk,
                            )
                        }
                        val more = placed.hidden[i]
                        if (more > 0) {
                            Txt(
                                "+$more",
                                Modifier.align(Alignment.TopEnd).padding(top = sizes.numberTop + 4.dp, end = 6.dp),
                                size = 11.sp,
                                weight = FontWeight.Medium,
                                color = p.muted,
                            )
                        }
                    }
                }

                // Event bars. A run spans its days in one piece, so a long event reads as one bar.
                for (run in placed.runs) {
                    if (run.row >= weeks) continue
                    val left = if (run.head) 4.dp else 0.dp
                    val right = if (run.tail) 4.dp else 0.dp
                    val inMonth = YearMonth.from(run.event.start) == vm.month || YearMonth.from(run.event.end) == vm.month
                    val shape = RoundedCornerShape(
                        topStart = if (run.head) 3.dp else 0.dp,
                        bottomStart = if (run.head) 3.dp else 0.dp,
                        topEnd = if (run.tail) 3.dp else 0.dp,
                        bottomEnd = if (run.tail) 3.dp else 0.dp,
                    )
                    val tone = vm.calendarColors[run.event.calendarId]?.let { Color(it) }
                    val delay = ((if (unfold) 1.05f else 0.5f) + (run.row * 7 + run.colStart) * 0.012f) * sp
                    Box(
                        Modifier
                            .offset(x = colW * run.colStart + left, y = rowH * run.row + sizes.barTop + sizes.barPitch * run.lane)
                            .width(colW * (run.colEnd - run.colStart + 1) - left - right)
                            .height(sizes.barPitch - 1.dp)
                            .clip(shape)
                            .drawWithContent {
                                val drawn = span(t(), delay, 0.4f * sp)
                                if (drawn > 0f) clipRect(right = size.width * drawn) { this@drawWithContent.drawContent() }
                            }
                            .background(if (run.event.hot) p.accent else tone?.let(p::tint) ?: p.softSolid, shape)
                            // A solid edge where the event begins, in the full color of its calendar.
                            .drawBehind { if (tone != null && run.head) drawRect(tone, size = Size(3.dp.toPx(), size.height)) }
                            .padding(start = if (tone != null && run.head) 6.dp else 4.dp, end = if (layout == HomeLayout.DESK) 1.dp else 4.dp),
                        contentAlignment = Alignment.CenterStart,
                    ) {
                        Txt(
                            run.event.title,
                            size = 11.sp,
                            weight = FontWeight.Medium,
                            color = if (run.event.hot) p.onAccent else if (inMonth) p.ink else p.muted,
                            lineHeight = with(density) { (sizes.barPitch - 1.dp).toSp() },
                            // The narrow days of the desk have no room to spend on dots.
                            overflow = if (layout == HomeLayout.DESK) TextOverflow.Clip else TextOverflow.Ellipsis,
                        )
                    }
                }

            }

            // One touch layer for the whole grid. Lifting in place is a tap: a bar opens its event, anywhere
            // else picks the day. Moving sideways turns the month, and any movement at all is never a tap.
            val onTap by rememberUpdatedState { at: Offset, w: Int, h: Int ->
                if (!vm.calendarGranted) {
                    askAccess()
                } else {
                    val col = (at.x / (w / 7f)).toInt().coerceIn(0, 6)
                    val rowPx = h / weeks.toFloat()
                    val row = (at.y / rowPx).toInt().coerceIn(0, weeks - 1)
                    val inCell = at.y - row * rowPx
                    val lane = with(density) { ((inCell - sizes.barTop.toPx()) / sizes.barPitch.toPx()) }
                    val hit: BarRun? = if (lane < 0f) null else placed.runs.firstOrNull {
                        it.row == row && it.lane == lane.toInt() && col in it.colStart..it.colEnd
                    }
                    vm.pickDay(row * 7 + col, hit?.event)
                }
            }
            val scope = rememberCoroutineScope()
            Box(
                Modifier.fillMaxSize().pointerInput(Unit) {
                    val fling = 400.dp.toPx()
                    var settling: Job? = null
                    fun settle() {
                        settling = scope.launch { animate(pull, 0f, animationSpec = tween(220)) { v, _ -> pull = v } }
                    }
                    awaitEachGesture {
                        val down = awaitFirstDown()
                        val velocity = VelocityTracker().apply { addPosition(down.uptimeMillis, down.position) }
                        var moved = false
                        var turning = false
                        var turn = 0
                        try {
                            while (true) {
                                val change = awaitPointerEvent().changes.firstOrNull { it.id == down.id } ?: break
                                val d = change.position - down.position
                                velocity.addPosition(change.uptimeMillis, change.position)
                                if (!moved && d.getDistance() > viewConfiguration.touchSlop) {
                                    moved = true
                                    // An open card keeps its month, so a swipe cannot throw away what was typed.
                                    turning = abs(d.x) > abs(d.y) && vm.editor == null
                                    if (turning) settling?.cancel()
                                }
                                if (turning) pull = d.x
                                if (moved) change.consume()
                                if (!change.pressed) {
                                    if (!moved) {
                                        change.consume()
                                        onTap(down.position, size.width, size.height)
                                    } else if (turning) {
                                        val v = velocity.calculateVelocity().x
                                        val flung = abs(v) > fling && v * d.x > 0f
                                        if (flung || abs(d.x) > size.width * 0.2f) turn = if (d.x < 0f) 1 else -1
                                    }
                                    break
                                }
                            }
                        } finally {
                            if (turning) {
                                if (turn != 0) {
                                    vm.shiftMonth(turn.toLong())
                                    // The next month comes in from the side the finger pulled it from.
                                    pull = turn * size.width * 0.3f
                                }
                                settle()
                            }
                        }
                    }
                },
            )

            if (!vm.calendarGranted) {
                Txt(
                    "Allow calendar access",
                    Modifier
                        // Centered in the fourth week, clear of the day numbers and the week lines.
                        .align(Alignment.TopCenter)
                        .offset(y = rowH * 3.5f - 14.dp)
                        .background(p.paper)
                        .padding(horizontal = 10.dp, vertical = 6.dp)
                        .drawBehind { drawLine(p.accent, Offset(0f, size.height), Offset(size.width, size.height), 1.dp.toPx()) }
                        .tap { askAccess() },
                    size = 15.sp,
                    weight = FontWeight.Medium,
                )
            }

            if (ed != null) {
                // Below or above the tapped week, wherever it hides less of it, and clear of the keyboard.
                var cardH by remember { mutableIntStateOf(with(density) { 216.dp.roundToPx() }) }
                var gridBottom by remember { mutableFloatStateOf(0f) }
                val rootH = LocalView.current.rootView.height
                val ime = WindowInsets.ime.getBottom(density)
                val row = ed.cell / 7
                val cardHDp = with(density) { cardH.toDp() }
                val covered = with(density) { max(0f, gridBottom - (rootH - ime)).toDp() }
                fun fit(y: Dp) = y.coerceAtMost(gridH - covered - cardHDp + sizes.cardSink).coerceAtLeast(-sizes.cardLift)
                fun hides(y: Dp) = (minOf(y + cardHDp, rowH * (row + 1)) - maxOf(y, rowH * row)).coerceAtLeast(0.dp)
                val top = listOf(fit(rowH * (row + 1) + 6.dp), fit(rowH * row - cardHDp - 6.dp)).minBy { hides(it) }
                val leftEdge = (colW * (ed.cell % 7) - 16.dp).coerceIn(0.dp, (gridW - CardWidth).coerceAtLeast(0.dp))
                Box(Modifier.fillMaxSize().onGloballyPositioned { gridBottom = it.boundsInWindow().bottom })
                EventCard(
                    vm,
                    ed,
                    // On the desk the keyboard would cover the month before a day was even looked at.
                    typeAtOnce = layout != HomeLayout.DESK,
                    modifier = Modifier
                        .offset(x = leftEdge, y = top)
                        .width(CardWidth)
                        .onSizeChanged { cardH = it.height },
                )
            }
        }
    }
}

/** Title, start and end date, which calendar, and Save. Dates are set here or by tapping days on the grid. */
@Composable
private fun EventCard(vm: LauncherViewModel, ed: EditorState, typeAtOnce: Boolean, modifier: Modifier = Modifier) {
    val p = LocalPalette.current
    val context = LocalContext.current
    val shape = RoundedCornerShape(12.dp)
    val titleFocus = remember { FocusRequester() }
    val isNew = ed.event == null
    LaunchedEffect(ed.cell, ed.event?.eventId) {
        if (isNew && typeAtOnce) runCatching { titleFocus.requestFocus() }
    }
    val calendar = vm.calendars.firstOrNull { it.id == ed.calendarId }

    Column(
        modifier
            .shadow(14.dp, shape)
            .background(p.paper, shape)
            .border(Hair, p.ink, shape)
            .clip(shape)
            .pointerInput(Unit) {}
            .heightIn(min = 216.dp)
            .padding(start = 16.dp, top = 8.dp, end = 16.dp, bottom = 4.dp),
    ) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            BasicTextField(
                value = ed.title,
                onValueChange = { text -> vm.edit { it.copy(title = text) } },
                modifier = Modifier
                    .weight(1f)
                    .height(40.dp)
                    .focusRequester(titleFocus)
                    .drawBehind {
                        val y = size.height - 0.5.dp.toPx()
                        drawLine(p.gridLine, Offset(0f, y), Offset(size.width, y), 1.dp.toPx())
                    }
                    .semantics { contentDescription = "Event title" },
                singleLine = true,
                textStyle = TextStyle(color = p.ink, fontSize = 17.sp, fontFamily = Inter),
                cursorBrush = SolidColor(p.accent),
                keyboardOptions = KeyboardOptions(capitalization = KeyboardCapitalization.Sentences, imeAction = ImeAction.Done),
                keyboardActions = KeyboardActions(onDone = { vm.saveEditor() }),
                decorationBox = { field ->
                    Box(contentAlignment = Alignment.CenterStart) {
                        if (ed.title.isEmpty()) Txt("New event", size = 17.sp, color = p.muted)
                        field()
                    }
                },
            )
            Box(
                Modifier
                    .offset(x = 12.dp)
                    .size(40.dp)
                    .semantics { contentDescription = if (ed.hot) "Highlighted in orange" else "Highlight in orange" }
                    .tap { vm.edit { it.copy(hot = !it.hot) } },
                contentAlignment = Alignment.Center,
            ) {
                Box(
                    Modifier
                        .size(16.dp)
                        .background(if (ed.hot) p.accent else Color.Transparent, CircleShape)
                        .border(1.5.dp, p.accent, CircleShape),
                )
            }
        }

        if (!ed.pickingCalendar) {
            Column(Modifier.padding(top = 4.dp)) {
                DateRow("Starts", ed.start.format(DayText), ed.field == DateField.START, ed.datesLocked, vm, DateField.START)
                DateRow("Ends", ed.end.format(DayText), ed.field == DateField.END, ed.datesLocked, vm, DateField.END)
                if (ed.datesLocked) {
                    // A repeating event keeps its dates here: changing one would need a choice the card does not offer.
                    Row(Modifier.height(40.dp), verticalAlignment = Alignment.CenterVertically) {
                        FieldLabel("Repeats")
                        Txt(
                            "Change dates in Calendar",
                            Modifier.weight(1f).tap {
                                val uri = ContentUris.withAppendedId(CalendarContract.Events.CONTENT_URI, ed.event!!.eventId)
                                try {
                                    context.startActivity(Intent(Intent.ACTION_VIEW, uri).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                                } catch (_: Exception) {
                                }
                            },
                            size = 13.sp,
                            weight = FontWeight.Medium,
                            color = p.muted,
                        )
                    }
                }
                Row(
                    Modifier.height(40.dp).tap(enabled = isNew && vm.calendars.isNotEmpty()) { vm.edit { it.copy(pickingCalendar = true) } },
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    FieldLabel("Calendar")
                    calendar?.let { CalendarDot(vm, it.id, Modifier.padding(end = 7.dp)) }
                    Txt(
                        calendar?.name ?: if (isNew) "No calendar to add to" else "Read from the phone",
                        Modifier.weight(1f, fill = false),
                        size = 15.sp,
                        weight = FontWeight.Medium,
                        color = if (calendar == null) p.muted else p.ink,
                    )
                    Txt(calendar?.account.orEmpty(), Modifier.padding(start = 6.dp).weight(1f), size = 12.sp, color = p.muted)
                    if (isNew && vm.calendars.size > 1) Icon(Glyph.DOWN, Modifier.padding(end = 1.dp), size = 16.dp)
                }
            }
        } else {
            Column(Modifier.padding(top = 4.dp).heightIn(max = 200.dp).verticalScroll(rememberScrollState())) {
                for (c in vm.calendars) {
                    val on = c.id == ed.calendarId
                    Row(
                        Modifier.fillMaxWidth().height(40.dp).tap { vm.edit { it.copy(calendarId = c.id, pickingCalendar = false) } },
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        CalendarDot(vm, c.id)
                        Txt(
                            c.name,
                            Modifier.padding(start = 8.dp).weight(1f, fill = false),
                            size = 15.sp,
                            weight = if (on) FontWeight.Bold else FontWeight.Medium,
                        )
                        Txt(c.account, Modifier.padding(start = 8.dp).weight(1f), size = 12.sp, color = p.muted)
                    }
                }
            }
        }

        Row(Modifier.requiredWidth(CardWidth - 16.dp).height(44.dp), verticalAlignment = Alignment.CenterVertically) {
            if (!isNew && !ed.datesLocked) {
                Box(Modifier.height(44.dp).tap { vm.deleteEvent() }.padding(horizontal = 8.dp), contentAlignment = Alignment.Center) {
                    Txt("Delete", size = 14.sp, weight = FontWeight.Medium, color = p.muted)
                }
            }
            Spacer(Modifier.weight(1f))
            Box(Modifier.height(44.dp).tap { vm.closeEditor() }.padding(horizontal = 10.dp), contentAlignment = Alignment.Center) {
                Txt("Cancel", size = 14.sp, weight = FontWeight.Medium)
            }
            val canSave = !isNew || ed.calendarId >= 0
            Box(
                Modifier.height(44.dp).tap(enabled = canSave) { vm.saveEditor() }.padding(start = 6.dp, end = 4.dp),
                contentAlignment = Alignment.Center,
            ) {
                Box(
                    Modifier
                        .height(30.dp)
                        .background(if (canSave) p.accent else p.softSolid, RoundedCornerShape(15.dp))
                        .padding(horizontal = 14.dp),
                    contentAlignment = Alignment.Center,
                ) {
                    Txt("Save", size = 14.sp, weight = FontWeight.Bold, color = if (canSave) p.onAccent else p.muted)
                }
            }
        }
    }
}

@Composable
private fun CalendarDot(vm: LauncherViewModel, calendarId: Long, modifier: Modifier = Modifier) {
    val color = vm.calendarColors[calendarId] ?: return
    Box(modifier.size(8.dp).background(Color(color), CircleShape))
}

@Composable
private fun FieldLabel(text: String) {
    Txt(text, Modifier.width(68.dp), size = 12.sp, weight = FontWeight.Medium, color = LocalPalette.current.muted, spacing = 0.04.em)
}

@Composable
private fun DateRow(label: String, value: String, active: Boolean, locked: Boolean, vm: LauncherViewModel, field: DateField) {
    val p = LocalPalette.current
    Row(Modifier.height(40.dp), verticalAlignment = Alignment.CenterVertically) {
        FieldLabel(label)
        Box(
            Modifier.weight(1f).height(40.dp).tap(enabled = !locked) { vm.edit { it.copy(field = field) } },
            contentAlignment = Alignment.CenterStart,
        ) {
            Txt(
                value,
                Modifier.drawBehind {
                    if (active && !locked) {
                        val y = size.height + 2.dp.toPx()
                        drawLine(p.accent, Offset(0f, y), Offset(size.width, y), 1.5.dp.toPx())
                    }
                },
                size = 15.sp,
                weight = FontWeight.Medium,
                color = if (locked) p.muted else p.ink,
                lineHeight = 24.sp,
            )
        }
        if (!locked) {
            Step(Glyph.LEFT, "$label one day earlier") { vm.shiftDate(field, -1) }
            Step(Glyph.RIGHT, "$label one day later") { vm.shiftDate(field, 1) }
        }
    }
}

@Composable
private fun Step(glyph: Glyph, label: String, onClick: () -> Unit) {
    Box(Modifier.offset(x = 8.dp).size(width = 34.dp, height = 40.dp).tap(onClick = onClick), contentAlignment = Alignment.Center) {
        Icon(glyph, Modifier.semantics { contentDescription = label }, size = 16.dp)
    }
}
