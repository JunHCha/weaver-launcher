package io.github.junhcha.weaver.launcher.ui

import android.view.HapticFeedbackConstants
import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.ExperimentalFoundationApi
import androidx.compose.foundation.background
import androidx.compose.foundation.combinedClickable
import androidx.compose.foundation.gestures.ScrollScope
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
import androidx.compose.foundation.layout.requiredSize
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.layout.wrapContentHeight
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.systemGestureExclusion
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.runtime.withFrameNanos
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.input.pointer.pointerInput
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
import androidx.compose.ui.unit.TextUnit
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
import java.time.format.DateTimeFormatter
import java.util.Locale
import kotlin.math.abs
import kotlin.math.exp
import kotlin.math.sign
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch

/** Search apps is the lowest thing: the switches slide up and down, so they stay clear of the system's home swipe. */
private val SearchBottom = 14.dp
private val SearchHeight = 44.dp
private val SwitchBottom = SearchBottom + SearchHeight + 12.dp

/** Tall enough for a switch to look like one that rocks up and down: nearly as tall as it is wide. */
private fun switchHeight(layout: HomeLayout) = when (layout) {
    HomeLayout.COVER -> 66.dp
    HomeLayout.SIDE -> 60.dp
    else -> 56.dp
}
private val ListPadding = 14.dp

/** How far the edge letters step in from under the finger while they are held, and how much more the nearest one does. */
private val StripShift = 40.dp
private val StripBulge = 24.dp

/** Letter spacing along the edge: at most, at least while still drawing every letter, and around the finger. */
private val LetterMax = 30.dp
private val LetterReadable = 20.dp
private val LetterOpen = 24.dp

/**
 * The app side of the launcher, bottom up: Search apps, the switch bar, then the scrolling list
 * with the edge letters. It is the whole cover screen and the right pane when unfolded.
 */
@Composable
fun AppPane(
    vm: LauncherViewModel,
    listState: LazyListState,
    layout: HomeLayout,
    leftRoom: Dp,
    onSearching: (Boolean) -> Unit,
    onSetAsHome: () -> Unit,
    modifier: Modifier = Modifier,
) {
    val p = LocalPalette.current
    val view = LocalView.current
    val focus = LocalFocusManager.current
    val density = LocalDensity.current
    val scope = rememberCoroutineScope()
    val compact = layout == HomeLayout.SIDE
    // Under the month the pane is wide and low: the list goes beside the clock and the switches, not between them.
    val split = layout == HomeLayout.STACKED
    var searchFocused by remember { mutableStateOf(false) }
    val padL = if (compact) 24.dp else 28.dp
    val stripW = if (compact) 44.dp else 48.dp
    val keyboard = WindowInsets.ime.getBottom(density) > 0
    val imeOpen = keyboard && !split
    val listTop = if (split) 6.dp else if (imeOpen) 16.dp else 112.dp
    val switchH = switchHeight(layout)
    val aboveSwitches = SwitchBottom + switchH + 10.dp
    val listBottom = if (split) 6.dp else SwitchBottom + switchH + 6.dp

    val list = vm.appList
    val sections = list.sections
    // Lines are drawn in once on the cover screen. Unfolded, the calendar does the drawing.
    val intro = rememberTimeline(Unit, 1.3f, enabled = !compact)

    var act by remember { mutableIntStateOf(0) }
    var scrub by remember { mutableStateOf<Float?>(null) }
    var lastScrub by remember { mutableFloatStateOf(0f) }
    val fish = remember { Animatable(0f) }
    var hold by remember { mutableStateOf<SwitchHold?>(null) }

    val open: (AppEntry) -> Unit = {
        focus.clearFocus()
        vm.launch(it)
    }

    val runner = remember(listState, scope) { ListRunner(listState, scope) }

    // The highlighted letter follows the list while it is scrolled by hand.
    val currentSections by rememberUpdatedState(sections)
    LaunchedEffect(listState) {
        snapshotFlow { Triple(listState.firstVisibleItemIndex, listState.isScrollInProgress, listState.canScrollForward) }
            .collect { (index, moving, more) ->
                val s = currentSections
                if (moving && scrub == null && !runner.running && s.isNotEmpty()) {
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
    DisposableEffect(Unit) { onDispose { onSearching(false) } }
    // Putting the keyboard away ends the search field's turn, which brings the month back.
    var hadKeyboard by remember { mutableStateOf(false) }
    LaunchedEffect(keyboard) {
        if (hadKeyboard && !keyboard && split && searchFocused) focus.clearFocus()
        hadKeyboard = keyboard
    }

    // Stacked, the keyboard of the event card may cover this pane: only its own search moves it up.
    BoxWithConstraints(if (split && !searchFocused) modifier else modifier.imePadding()) {
        val paneW = if (split) maxWidth / 2 else maxWidth
        val listW = maxWidth - (if (split) paneW else 0.dp)
        // The letters take the height of the list and no more: higher up is out of a thumb's reach.
        val stripTop = listTop + ListPadding
        val stripBottom = listBottom + 8.dp
        val stripH = (maxHeight - stripTop - stripBottom).coerceAtLeast(0.dp)
        val n = sections.size
        val edge = remember(n, stripH, density) {
            with(density) { EdgeLayout(n, stripH.toPx(), LetterMax.toPx(), LetterReadable.toPx(), LetterOpen.toPx()) }
        }

        if (!imeOpen) {
            // Beside the list there is a whole column for the clock, so it grows to the width and stands in the middle.
            val clear by animateFloatAsState(if (split && hold != null) TipDim else 1f, tween(120), label = "clock")
            val place = if (split) {
                Modifier.padding(start = padL, bottom = SwitchBottom + switchH).fillMaxHeight().wrapContentHeight(ClockHeight)
            } else {
                Modifier.padding(start = padL, top = 28.dp)
            }
            // The AirPods rings go beside the small clock, and under the large one, which gives up some size for them.
            val scale by animateFloatAsState(if (split) clockScale(paneW - padL * 2, fill = !vm.showsPods) else 1f, tween(260), label = "clockScale")
            Row(place.width(paneW - padL * 2).graphicsLayer { alpha = clear }) {
                Column(if (split) Modifier.weight(1f) else Modifier) {
                    ClockFace(scale)
                    Row(Modifier.padding(top = 6.dp), verticalAlignment = Alignment.CenterVertically) {
                        DateLine(if (split) 16.sp else 14.sp)
                        // The narrow pane has room for one of the two.
                        if (!vm.isDefaultHome && !(compact && vm.showsPods)) {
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
                    if (split) PodsBelow(vm, 46.dp, Modifier.padding(top = 14.dp))
                }
                if (!split) PodsBeside(vm, 74.dp, Modifier.padding(start = 16.dp).weight(1f))
            }
        }

        LazyColumn(
            state = listState,
            modifier = Modifier
                .align(Alignment.TopEnd)
                .padding(top = listTop, bottom = listBottom, end = stripW)
                .width(listW - stripW)
                .fillMaxHeight()
                .fadeEdges(14.dp, 28.dp),
            contentPadding = PaddingValues(start = if (split) 12.dp else padL, end = 10.dp, top = ListPadding, bottom = if (split) 40.dp else 100.dp),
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

        // Paper behind the letters while they are pulled in over the list.
        Box(
            Modifier
                .align(Alignment.TopEnd)
                .padding(top = listTop, bottom = listBottom)
                .width(stripW + StripShift + StripBulge + 28.dp)
                .fillMaxHeight()
                .graphicsLayer { alpha = fish.value }
                .background(Brush.horizontalGradient(0f to p.paper.copy(alpha = 0f), 0.35f to p.paper, 1f to p.paper)),
        )

        // Edge letters. Dragging along them scrubs through the list.
        fun jump(i: Int) {
            if (i !in sections.indices) return
            if (i != act) view.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
            act = i
            runner.goTo(sections[i].firstRow)
        }
        Column(
            modifier = Modifier
                .align(Alignment.TopEnd)
                .padding(top = stripTop, bottom = stripBottom)
                .width(stripW)
                .semantics { contentDescription = "Letters. Slide along them to move through the list." }
                .fillMaxHeight()
                .alpha(if (list.searching) 0.28f else 1f)
                // The letters sit on the screen edge: keep the system's edge swipe from taking the drag.
                .systemGestureExclusion()
                .pointerInput(edge, list.searching) {
                    if (list.searching || n == 0) return@pointerInput
                    awaitEachGesture {
                        val down = awaitFirstDown()
                        down.consume()
                        fun at(y: Float) {
                            val f = edge.at(y)
                            scrub = f
                            lastScrub = f
                            jump(f.toInt())
                        }
                        scope.launch { fish.animateTo(1f, tween(110)) }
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
                EdgeMark(
                    section,
                    on = i == act,
                    rests = edge.rests(i, act),
                    itemH = with(density) { edge.pitch.toDp() },
                    restY = edge.restY(i),
                    held = { fish.value },
                    spot = { edge.held(i, lastScrub) },
                )
            }
        }

        val f = scrub
        if (f != null && sections.isNotEmpty()) {
            val current = sections[act.coerceIn(0, sections.lastIndex)]
            Box(
                Modifier
                    .align(Alignment.TopEnd)
                    .offset(x = -(stripW + StripShift + StripBulge + 10.dp), y = stripTop + with(density) { edge.center(f).toDp() } - 28.dp)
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
                .padding(start = padL, bottom = SearchBottom)
                .width(paneW - padL * 2)
                .height(SearchHeight)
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
                    .onFocusChanged {
                        searchFocused = it.isFocused
                        onSearching(it.isFocused)
                    }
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
                .padding(start = padL, bottom = SwitchBottom)
                .width(paneW - padL * 2)
                .height(switchH),
        )

        AssignPanel(
            vm,
            Modifier
                .align(Alignment.BottomStart)
                .padding(start = padL, bottom = aboveSwitches)
                .width(paneW - padL * 2),
        )

        hold?.let { h ->
            Box(Modifier.align(Alignment.BottomStart)) {
                SwitchTooltip(
                    names = SwitchPos.entries.map { vm.appOn(h.switch, it)?.label ?: "Empty" },
                    active = h.pos.ordinal,
                    centerX = padL + (paneW - padL * 2) / SWITCH_COUNT * (h.switch + 0.5f),
                    leftRoom = leftRoom,
                    bottom = aboveSwitches,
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

/**
 * One letter on the edge. At rest it sits at [restY] and shows only if it [rests]. As [held] goes from 0 to 1
 * the column slides in from under the finger and the letter moves to its [spot]. No disc behind the current
 * letter: at this spacing it would run into the neighbours.
 */
@Composable
private fun EdgeMark(
    section: Section,
    on: Boolean,
    rests: Boolean,
    itemH: Dp,
    restY: Float,
    held: () -> Float,
    spot: () -> EdgeSpot,
) {
    val p = LocalPalette.current
    val color = if (on) p.accent else p.ink
    val shown by animateFloatAsState(if (rests) 1f else 0f, tween(140), label = "letter")
    Box(
        Modifier
            .fillMaxWidth()
            .height(itemH)
            .graphicsLayer {
                val h = held()
                val s = spot()
                translationX = -h * (StripShift.toPx() + StripBulge.toPx() * s.grow)
                translationY = h * (s.y - restY)
                alpha = shown + (s.alpha - shown) * h
                scaleX = 1f + 0.8f * s.grow * h
                scaleY = scaleX
            }
            .semantics { contentDescription = "Jump to ${section.label}" },
        contentAlignment = Alignment.Center,
    ) {
        Box(Modifier.requiredSize(24.dp), contentAlignment = Alignment.Center) {
            if (section.recent) {
                Canvas(Modifier.size(15.dp)) {
                    val u = size.minDimension / 14f
                    drawCircle(color, 5.2f * u, style = Stroke(1.6f * u))
                    drawLine(color, Offset(7f * u, 4.2f * u), Offset(7f * u, 7f * u), 1.6f * u, StrokeCap.Round)
                    drawLine(color, Offset(7f * u, 7f * u), Offset(8.9f * u, 8.4f * u), 1.6f * u, StrokeCap.Round)
                }
            } else {
                Txt(
                    section.label,
                    size = with(LocalDensity.current) { 14.dp.toSp() },
                    weight = if (on) FontWeight.Bold else FontWeight.Medium,
                    color = color,
                    family = Grotesk,
                )
            }
        }
    }
}

/**
 * Runs the list to a row fast enough to keep up with the finger, but always by passing the rows on the way,
 * so it is clear which direction the list went. A new target while running just bends the same run.
 */
private class ListRunner(private val list: LazyListState, private val scope: CoroutineScope) {
    private var target = 0
    private var job: Job? = null
    val running: Boolean get() = job?.isActive == true

    fun goTo(row: Int) {
        target = row
        if (!running) job = scope.launch { list.scroll { run() } }
    }

    private suspend fun ScrollScope.run() {
        var last = withFrameNanos { it }
        while (true) {
            val now = withFrameNanos { it }
            val dt = ((now - last) / 1e9f).coerceIn(0.001f, 0.032f)
            last = now
            val left = distance()
            if (abs(left) < 1f) return
            val top = list.layoutInfo.viewportSize.height * MAX_SCREENS_PER_SECOND * dt
            val step = (left * (1f - exp(-dt / 0.09f))).coerceIn(-top, top)
            // At least a pixel, or the last stretch would never close. The list ends where it ends.
            val asked = if (abs(step) < 1f) sign(left) else step
            if (scrollBy(asked) == 0f) return
        }
    }

    /** Pixels to the target row: exact once it is laid out, until then guessed from the rows in view. */
    private fun distance(): Float {
        val rows = list.layoutInfo.visibleItemsInfo
        rows.firstOrNull { it.index == target }?.let { return it.offset.toFloat() }
        val first = rows.firstOrNull() ?: return 0f
        val end = rows.last()
        val each = (end.offset + end.size - first.offset).toFloat() / rows.size
        return if (target < first.index) first.offset - each * (first.index - target) else end.offset + each * (target - end.index)
    }

    private companion object {
        const val MAX_SCREENS_PER_SECOND = 22f
    }
}

private val DateText = DateTimeFormatter.ofPattern("EEEE, MMMM d", Locale.ENGLISH)

@Composable
fun DateLine(size: TextUnit = 14.sp) {
    val now by rememberNow(60_000L)
    Txt(now.format(DateText), size = size, color = LocalPalette.current.muted, lineHeight = 20.sp)
}
