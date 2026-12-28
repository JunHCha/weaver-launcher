package io.github.junhcha.weaver.launcher.ui

import android.content.Intent
import android.provider.AlarmClock
import android.text.format.DateFormat
import android.view.HapticFeedbackConstants
import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.ExperimentalFoundationApi
import androidx.compose.foundation.background
import androidx.compose.foundation.combinedClickable
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.ime
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.systemGestureExclusion
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardCapitalization
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.em
import androidx.compose.ui.unit.sp
import io.github.junhcha.weaver.launcher.LauncherViewModel
import io.github.junhcha.weaver.launcher.apps.AppEntry
import io.github.junhcha.weaver.launcher.apps.ListRow
import io.github.junhcha.weaver.launcher.apps.Section
import io.github.junhcha.weaver.launcher.apps.sectionAt
import io.github.junhcha.weaver.launcher.dock.SWITCH_COUNT
import io.github.junhcha.weaver.launcher.dock.SwitchPos
import io.github.junhcha.weaver.launcher.theme.Grotesk
import io.github.junhcha.weaver.launcher.theme.Inter
import io.github.junhcha.weaver.launcher.theme.LocalPalette
import java.time.LocalDateTime
import java.time.format.DateTimeFormatter
import java.util.Locale
import kotlin.math.exp
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

private val ListBottom = 124.dp

/**
 * The app side of the launcher, bottom up: the switch bar, Search apps, then the scrolling list
 * with the edge letters. It is the whole cover screen and the right pane when unfolded.
 */
@Composable
fun AppPane(
    vm: LauncherViewModel,
    listState: LazyListState,
    compact: Boolean,
    leftRoom: Dp,
    onSetAsHome: () -> Unit,
    modifier: Modifier = Modifier,
) {
    val p = LocalPalette.current
    val view = LocalView.current
    val focus = LocalFocusManager.current
    val density = LocalDensity.current
    val scope = rememberCoroutineScope()
    val padL = if (compact) 24.dp else 28.dp
    val stripW = if (compact) 44.dp else 48.dp
    val imeOpen = WindowInsets.ime.getBottom(density) > 0
    val listTop = if (imeOpen) 16.dp else 112.dp

    val list = vm.appList
    val sections = list.sections
    // Lines are drawn in once on the cover screen. Unfolded, the calendar does the drawing.
    val intro = rememberTimeline(Unit, 1.3f, enabled = !compact)

    var act by remember { mutableIntStateOf(0) }
    var scrub by remember { mutableStateOf<Float?>(null) }
    var lastScrub by remember { mutableFloatStateOf(0f) }
    val fish = remember { Animatable(0f) }
    var hold by remember { mutableStateOf<SwitchHold?>(null) }
    var searchFocused by remember { mutableStateOf(false) }

    val open: (AppEntry) -> Unit = {
        focus.clearFocus()
        vm.launch(it)
    }

    // The highlighted letter follows the list while it is scrolled by hand.
    val currentSections by rememberUpdatedState(sections)
    LaunchedEffect(listState) {
        snapshotFlow { Triple(listState.firstVisibleItemIndex, listState.isScrollInProgress, listState.canScrollForward) }
            .collect { (index, moving, more) ->
                val s = currentSections
                if (moving && scrub == null && s.isNotEmpty()) {
                    act = if (!more && index > 0) s.lastIndex else sectionAt(s, index)
                }
            }
    }
    LaunchedEffect(sections.size) { act = act.coerceIn(0, (sections.size - 1).coerceAtLeast(0)) }
    LaunchedEffect(vm.homeTick, vm.query) {
        listState.scrollToItem(0)
        act = 0
    }
    LaunchedEffect(vm.homeTick) { if (vm.homeTick > 0) focus.clearFocus() }

    BoxWithConstraints(modifier.imePadding()) {
        val paneW = maxWidth
        val stripH = (maxHeight - listTop - ListBottom).coerceAtLeast(0.dp)
        val n = sections.size
        val itemH = if (n == 0) 26.dp else (stripH / n).coerceAtMost(26.dp)
        val stripTop = (stripH - itemH * n) / 2

        if (!imeOpen) {
            Column(Modifier.padding(start = padL, top = 28.dp, end = padL)) {
                ClockFace()
                Row(Modifier.padding(top = 6.dp), verticalAlignment = Alignment.CenterVertically) {
                    DateLine()
                    if (!vm.isDefaultHome) {
                        Txt(
                            "Set as home",
                            Modifier
                                .padding(start = 12.dp)
                                .drawBehind {
                                    drawLine(p.accent, Offset(0f, size.height), Offset(size.width, size.height), 1.dp.toPx())
                                }
                                .tap(onClick = onSetAsHome),
                            size = 14.sp,
                            weight = FontWeight.Medium,
                        )
                    }
                }
            }
        }

        LazyColumn(
            state = listState,
            modifier = Modifier
                .padding(top = listTop, bottom = ListBottom)
                .width(paneW - stripW)
                .fillMaxHeight()
                .fadeEdges(14.dp, 28.dp),
            contentPadding = PaddingValues(start = padL, end = 10.dp, top = 14.dp, bottom = 100.dp),
        ) {
            itemsIndexed(list.rows, key = { _, row -> row.id }, contentType = { _, row -> row is ListRow.Header }) { index, row ->
                when (row) {
                    is ListRow.Header -> SectionHeader(
                        title = row.title,
                        active = !list.searching && row.section == act,
                        first = index == 0,
                        drawn = { if (list.searching) 1f else span(intro.value, 0.1f + minOf(row.section, 8) * 0.05f, 0.7f) },
                    )
                    is ListRow.App -> AppRow(vm, row, open)
                }
            }
        }

        // Edge letters. Dragging along them scrubs through the list.
        val itemHPx = with(density) { itemH.toPx() }
        fun jump(i: Int) {
            if (i !in sections.indices) return
            if (i != act) view.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
            act = i
            scope.launch { listState.scrollToItem(sections[i].firstRow) }
        }
        Column(
            modifier = Modifier
                .align(Alignment.TopEnd)
                .padding(top = listTop, bottom = ListBottom)
                .width(stripW)
                .fillMaxHeight()
                .alpha(if (list.searching) 0.28f else 1f)
                // The letters sit on the screen edge: keep the system's edge swipe from taking the drag.
                .systemGestureExclusion()
                .pointerInput(n, itemHPx, list.searching) {
                    if (list.searching || n == 0) return@pointerInput
                    awaitEachGesture {
                        val down = awaitFirstDown()
                        down.consume()
                        fun at(y: Float) {
                            val top = (size.height - n * itemHPx) / 2f
                            val f = ((y - top) / itemHPx).coerceIn(0f, n - 0.001f)
                            scrub = f
                            lastScrub = f
                            jump(f.toInt())
                        }
                        scope.launch { fish.snapTo(1f) }
                        at(down.position.y)
                        try {
                            while (true) {
                                val change = awaitPointerEvent().changes.firstOrNull { it.id == down.id } ?: break
                                change.consume()
                                if (!change.pressed) break
                                at(change.position.y)
                            }
                        } finally {
                            scrub = null
                            scope.launch { fish.animateTo(0f, tween(200)) }
                        }
                    }
                },
            verticalArrangement = Arrangement.Center,
        ) {
            sections.forEachIndexed { i, section ->
                EdgeMark(section, on = i == act, itemH = itemH) {
                    val d = i + 0.5f - lastScrub
                    fish.value * exp(-(d * d) / 5f)
                }
            }
        }

        val f = scrub
        if (f != null && sections.isNotEmpty()) {
            val current = sections[act.coerceIn(0, sections.lastIndex)]
            Box(
                Modifier
                    .align(Alignment.TopEnd)
                    .offset(x = -(stripW + 16.dp), y = listTop + stripTop + itemH * f - 28.dp)
                    .height(56.dp)
                    .widthIn(min = 56.dp)
                    .background(p.accent, RoundedCornerShape(28.dp))
                    .padding(horizontal = 16.dp),
                contentAlignment = Alignment.Center,
            ) {
                Txt(
                    current.label,
                    size = if (current.recent) 16.sp else 26.sp,
                    weight = FontWeight.Bold,
                    color = p.onAccent,
                    family = Grotesk,
                )
            }
        }

        // Search apps
        Row(
            Modifier
                .align(Alignment.BottomStart)
                .padding(start = padL, end = padL, bottom = 72.dp)
                .fillMaxWidth()
                .height(44.dp)
                .drawBehind {
                    val drawn = span(intro.value, 0.3f, 0.7f)
                    val stroke = if (searchFocused) 1.dp.toPx() else Hair.toPx()
                    val y = size.height - stroke / 2
                    drawLine(if (searchFocused) p.accent else p.ink, Offset(0f, y), Offset(size.width * drawn, y), stroke)
                },
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Canvas(Modifier.size(18.dp)) { drawGlyph(Glyph.SEARCH, p.ink, span(intro.value, 0.3f, 0.8f)) }
            BasicTextField(
                value = vm.query,
                onValueChange = { vm.query = it },
                modifier = Modifier
                    .padding(start = 10.dp)
                    .weight(1f)
                    .onFocusChanged { searchFocused = it.isFocused }
                    .semantics { contentDescription = "Search apps" },
                singleLine = true,
                textStyle = TextStyle(color = p.ink, fontSize = 17.sp, fontFamily = Inter),
                cursorBrush = SolidColor(p.accent),
                keyboardOptions = KeyboardOptions(
                    capitalization = KeyboardCapitalization.None,
                    autoCorrectEnabled = false,
                    imeAction = ImeAction.Go,
                ),
                keyboardActions = KeyboardActions(onGo = {
                    val hit = vm.appList.rows.firstNotNullOfOrNull { (it as? ListRow.App)?.app }
                    if (vm.query.isNotBlank() && hit != null) open(hit) else focus.clearFocus()
                }),
                decorationBox = { field ->
                    Box(contentAlignment = Alignment.CenterStart) {
                        if (vm.query.isEmpty()) Txt("Search apps", size = 17.sp, color = p.muted)
                        field()
                    }
                },
            )
            if (vm.query.isNotEmpty()) {
                Box(
                    Modifier.offset(x = 13.dp).size(44.dp).tap { vm.query = "" },
                    contentAlignment = Alignment.Center,
                ) {
                    Icon(Glyph.CLOSE, Modifier.semantics { contentDescription = "Clear search" })
                }
            }
        }

        SwitchBar(
            hold = hold,
            onHold = { hold = it },
            onRelease = { switch, pos ->
                hold = null
                if (pos != null) {
                    focus.clearFocus()
                    vm.throwSwitch(switch, pos)
                }
            },
            modifier = Modifier
                .align(Alignment.BottomStart)
                .padding(start = padL, end = padL, bottom = 14.dp)
                .fillMaxWidth()
                .height(48.dp),
        )

        AssignPanel(
            vm,
            Modifier
                .align(Alignment.BottomStart)
                .padding(start = padL, end = padL, bottom = 70.dp)
                .fillMaxWidth(),
        )

        hold?.let { h ->
            Box(Modifier.align(Alignment.BottomStart)) {
                SwitchTooltip(
                    names = SwitchPos.entries.map { vm.appOn(h.switch, it)?.label ?: "Empty" },
                    active = h.pos.ordinal,
                    centerX = padL + (paneW - padL * 2) / SWITCH_COUNT * (h.switch + 0.5f),
                    leftRoom = leftRoom,
                    // Above the search field, so the thumb on the switch does not cover it.
                    bottom = 124.dp,
                )
            }
        }
    }
}

@Composable
private fun SectionHeader(title: String, active: Boolean, first: Boolean, drawn: () -> Float) {
    val p = LocalPalette.current
    Row(
        Modifier.padding(top = if (first) 0.dp else 18.dp).height(28.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Txt(title, size = 11.sp, weight = FontWeight.Medium, color = if (active) p.ink else p.muted, spacing = 0.08.em)
        Box(
            Modifier.padding(start = 10.dp).weight(1f).height(1.dp).drawBehind {
                val stroke = if (active) 1.dp.toPx() else Hair.toPx()
                drawLine(
                    if (active) p.accent else p.ink,
                    Offset(0f, size.height / 2),
                    Offset(size.width * drawn(), size.height / 2),
                    stroke,
                )
            },
        )
    }
}

@OptIn(ExperimentalFoundationApi::class)
@Composable
private fun AppRow(vm: LauncherViewModel, row: ListRow.App, open: (AppEntry) -> Unit) {
    val p = LocalPalette.current
    val view = LocalView.current
    val app = row.app
    Column {
        Box(
            Modifier
                .fillMaxWidth()
                .heightIn(min = if (row.large) 46.dp else 44.dp)
                .combinedClickable(
                    interactionSource = null,
                    indication = null,
                    onLongClickLabel = "App actions",
                    onLongClick = {
                        view.performHapticFeedback(HapticFeedbackConstants.LONG_PRESS)
                        vm.assigning = null
                        vm.menuRow = row.id
                    },
                    onClick = { if (vm.menuRow != null) vm.menuRow = null else open(app) },
                ),
            contentAlignment = Alignment.CenterStart,
        ) {
            Txt(
                app.label,
                size = if (row.large) 20.sp else 17.sp,
                weight = if (row.large) FontWeight.Medium else FontWeight.Normal,
                spacing = (-0.015).em,
            )
        }
        if (vm.menuRow == row.id) {
            Row(
                Modifier
                    .offset(x = (-8).dp, y = (-4).dp)
                    .padding(bottom = 4.dp)
                    .fillMaxWidth()
                    .height(40.dp)
                    .drawBehind {
                        val y = size.height - Hair.toPx() / 2
                        drawLine(p.gridLine, Offset(0f, y), Offset(size.width, y), Hair.toPx())
                    },
                verticalAlignment = Alignment.CenterVertically,
            ) {
                MenuAction("Assign to switch", p.ink) {
                    vm.menuRow = null
                    vm.assigning = app
                }
                MenuAction("App info", p.ink) { vm.showInfo(app) }
                if (app.removable) MenuAction("Uninstall", p.muted) { vm.uninstall(app) }
            }
        }
    }
}

@Composable
private fun MenuAction(label: String, color: androidx.compose.ui.graphics.Color, onClick: () -> Unit) {
    Box(Modifier.height(40.dp).tap(onClick = onClick).padding(horizontal = 8.dp), contentAlignment = Alignment.Center) {
        Txt(label, size = 13.sp, weight = FontWeight.Medium, color = color)
    }
}

/** One letter on the edge. [bulge] is how far the fisheye pushes it out, 0..1. */
@Composable
private fun EdgeMark(section: Section, on: Boolean, itemH: Dp, bulge: () -> Float) {
    val p = LocalPalette.current
    val chip = (itemH + 2.dp).coerceAtMost(24.dp)
    val lifted = bulge() > 0.25f
    val color = if (on) p.onAccent else if (lifted) p.ink else p.muted
    Box(
        Modifier
            .fillMaxWidth()
            .height(itemH)
            .graphicsLayer {
                val g = bulge()
                translationX = -30.dp.toPx() * g
                scaleX = 1f + 0.8f * g
                scaleY = 1f + 0.8f * g
            }
            .semantics { contentDescription = "Jump to ${section.label}" },
        contentAlignment = Alignment.Center,
    ) {
        Box(
            Modifier.size(chip).background(if (on) p.accent else androidx.compose.ui.graphics.Color.Transparent, CircleShape),
            contentAlignment = Alignment.Center,
        ) {
            if (section.recent) {
                Canvas(Modifier.size(minOf(13.dp, chip * 0.6f))) {
                    val u = size.minDimension / 14f
                    drawCircle(color, 5.2f * u, style = Stroke(1.6f * u))
                    drawLine(color, Offset(7f * u, 4.2f * u), Offset(7f * u, 7f * u), 1.6f * u, StrokeCap.Round)
                    drawLine(color, Offset(7f * u, 7f * u), Offset(8.9f * u, 8.4f * u), 1.6f * u, StrokeCap.Round)
                }
            } else {
                Txt(
                    section.label,
                    size = minOf(12f, itemH.value * 0.8f).sp,
                    weight = if (on) FontWeight.Bold else FontWeight.Medium,
                    color = color,
                    family = Grotesk,
                )
            }
        }
    }
}

@Composable
private fun rememberNow(): LocalDateTime {
    val now by produceState(LocalDateTime.now()) {
        while (true) {
            value = LocalDateTime.now()
            delay(60_000L - System.currentTimeMillis() % 60_000L + 20L)
        }
    }
    return now
}

/** The clock. The colon is two drawn dots, so it sits level with the digits in any font size. */
@Composable
fun ClockFace(size: Int = 48) {
    val p = LocalPalette.current
    val context = LocalContext.current
    val now = rememberNow()
    val hour = if (DateFormat.is24HourFormat(context)) now.hour else ((now.hour + 11) % 12 + 1)
    val hh = if (DateFormat.is24HourFormat(context)) "%02d".format(hour) else hour.toString()
    val mm = "%02d".format(now.minute)
    val unit = size.dp
    Row(
        Modifier
            .semantics(mergeDescendants = true) { contentDescription = "$hh:$mm" }
            .tap {
                try {
                    context.startActivity(Intent(AlarmClock.ACTION_SHOW_ALARMS).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                } catch (_: Exception) {
                }
            },
        verticalAlignment = Alignment.CenterVertically,
    ) {
        val digits: @Composable (String) -> Unit = {
            Txt(it, size = size.sp, weight = FontWeight.Medium, family = Grotesk, spacing = (-0.04).em, lineHeight = size.sp)
        }
        digits(hh)
        Column(
            Modifier.padding(start = unit * 0.12f, end = unit * 0.08f),
            verticalArrangement = Arrangement.spacedBy(unit * 0.2f),
        ) {
            repeat(2) { Box(Modifier.size(unit * 0.12f).background(p.accent, CircleShape)) }
        }
        digits(mm)
    }
}

private val DateText = DateTimeFormatter.ofPattern("EEEE, MMMM d", Locale.ENGLISH)

@Composable
fun DateLine() {
    Txt(rememberNow().format(DateText), size = 14.sp, color = LocalPalette.current.muted, lineHeight = 20.sp)
}
