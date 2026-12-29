package io.github.junhcha.weaver.launcher.ui

import androidx.activity.compose.BackHandler
import androidx.compose.animation.core.animateDpAsState
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.displayCutout
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.systemBars
import androidx.compose.foundation.layout.union
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.foundation.layout.wrapContentHeight
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clipToBounds
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.unit.dp
import io.github.junhcha.weaver.launcher.LauncherViewModel
import io.github.junhcha.weaver.launcher.theme.LocalPalette

/** Share of the screen given to the calendar: between half and two thirds. */
private const val CALENDAR_SHARE = 516f / 868f
private const val DESK_CALENDAR_SHARE = 0.56f
private const val STACKED_CALENDAR_SHARE = 0.58f

@Composable
fun Home(vm: LauncherViewModel, onSetAsHome: () -> Unit) {
    val p = LocalPalette.current
    val listState = rememberLazyListState()
    var searching by remember { mutableStateOf(false) }
    // Home is the bottom of the stack: Back only closes what is open here.
    BackHandler { vm.dismiss() }

    BoxWithConstraints(
        Modifier
            .fillMaxSize()
            .background(p.paper)
            .windowInsetsPadding(WindowInsets.systemBars.union(WindowInsets.displayCutout)),
    ) {
        when (val layout = HomeLayout.of(maxWidth, maxHeight)) {
            HomeLayout.COVER -> AppPane(vm, listState, layout, leftRoom = 0.dp, { searching = it }, onSetAsHome, Modifier.fillMaxSize())

            HomeLayout.SIDE, HomeLayout.DESK -> {
                val calendarW = maxWidth * (if (layout == HomeLayout.DESK) DESK_CALENDAR_SHARE else CALENDAR_SHARE)
                // Unfolding starts with one line down the divide; the calendar is then drawn out from it. It lies under the
                // panes, so that nothing they open is cut by it.
                val hinge = rememberTimeline(layout, 0.6f)
                Canvas(Modifier.fillMaxSize()) {
                    val x = calendarW.toPx()
                    val top = (if (layout == HomeLayout.DESK) 14.dp else 28.dp).toPx()
                    val length = (size.height - top * 2) * span(hinge.value, 0f, 0.6f)
                    if (length > 0f) drawLine(p.ink, Offset(x, top), Offset(x, top + length), Hair.toPx())
                }
                Row(Modifier.fillMaxSize()) {
                    CalendarPane(vm, layout, Modifier.width(calendarW).fillMaxHeight())
                    val rest = Modifier.weight(1f).fillMaxHeight()
                    if (layout == HomeLayout.DESK) {
                        DeskPane(vm, leftRoom = calendarW, modifier = rest)
                    } else {
                        AppPane(vm, listState, layout, leftRoom = calendarW, { searching = it }, onSetAsHome, rest)
                    }
                }
            }

            HomeLayout.STACKED -> {
                val full = maxHeight * STACKED_CALENDAR_SHARE
                // The keyboard and the results need the room, so the month slides away while searching.
                val away = searching || vm.query.isNotBlank()
                val calendarH by animateDpAsState(if (away) 0.dp else full, tween(240), label = "calendar")
                val hinge = rememberTimeline(layout, 0.6f)
                Canvas(Modifier.fillMaxSize()) {
                    val y = calendarH.toPx()
                    val side = 28.dp.toPx()
                    val length = (size.width - side * 2) * span(hinge.value, 0f, 0.6f)
                    if (length > 0f && y > 0f) drawLine(p.ink, Offset(side, y), Offset(side + length, y), Hair.toPx())
                }
                Column(Modifier.fillMaxSize()) {
                    Box(Modifier.fillMaxWidth().height(calendarH).clipToBounds()) {
                        CalendarPane(vm, layout, Modifier.wrapContentHeight(Alignment.Bottom, unbounded = true).height(full).fillMaxWidth())
                    }
                    AppPane(vm, listState, layout, leftRoom = 0.dp, { searching = it }, onSetAsHome, Modifier.weight(1f).fillMaxWidth())
                }
            }
        }
    }
}
