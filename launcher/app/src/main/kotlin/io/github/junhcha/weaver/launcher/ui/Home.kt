package io.github.junhcha.weaver.launcher.ui

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.displayCutout
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.systemBars
import androidx.compose.foundation.layout.union
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.unit.dp
import io.github.junhcha.weaver.launcher.LauncherViewModel
import io.github.junhcha.weaver.launcher.theme.LocalPalette

/** Width from which the screen counts as unfolded and the calendar joins the app list. */
private val UnfoldedFrom = 600.dp

/** Share of the unfolded width given to the calendar: between half and two thirds. */
private const val CALENDAR_SHARE = 516f / 868f

@Composable
fun Home(vm: LauncherViewModel, onSetAsHome: () -> Unit) {
    val p = LocalPalette.current
    val listState = rememberLazyListState()
    // Home is the bottom of the stack: Back only closes what is open here.
    BackHandler { vm.dismiss() }

    BoxWithConstraints(
        Modifier
            .fillMaxSize()
            .background(p.paper)
            .windowInsetsPadding(WindowInsets.systemBars.union(WindowInsets.displayCutout)),
    ) {
        if (maxWidth >= UnfoldedFrom) {
            val calendarW = maxWidth * CALENDAR_SHARE
            // Unfolding starts with one line down the divide; the calendar is then drawn out from it.
            val hinge = rememberTimeline(Unit, 0.6f)
            Row(Modifier.fillMaxSize()) {
                CalendarPane(vm, Modifier.width(calendarW).fillMaxHeight())
                AppPane(vm, listState, compact = true, leftRoom = calendarW, onSetAsHome = onSetAsHome, modifier = Modifier.weight(1f).fillMaxHeight())
            }
            Canvas(Modifier.fillMaxSize()) {
                val x = calendarW.toPx()
                val top = 28.dp.toPx()
                val length = (size.height - top * 2) * span(hinge.value, 0f, 0.6f)
                if (length > 0f) drawLine(p.ink, Offset(x, top), Offset(x, top + length), Hair.toPx())
            }
        } else {
            AppPane(vm, listState, compact = false, leftRoom = 0.dp, onSetAsHome = onSetAsHome, modifier = Modifier.fillMaxSize())
        }
    }
}
