package io.github.junhcha.weaver.launcher.ui

import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.core.tween
import androidx.compose.animation.expandVertically
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.shrinkVertically
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.TextUnit
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import io.github.junhcha.weaver.launcher.LauncherViewModel
import io.github.junhcha.weaver.launcher.theme.LocalPalette
import java.time.format.DateTimeFormatter
import java.util.Locale

/** Narrower than this, the date's line has room for the battery or for Set as home, not both. */
private val RoomForBoth = 400.dp

/** Narrower than this, the longest weekday and month would run into the battery. */
private val RoomForWeekday = 320.dp

/** The clock over a list. What the phone has to say stands at the far end of its two lines: the badges, then the battery. */
@Composable
fun ClockHead(vm: LauncherViewModel, width: Dp, onSetAsHome: () -> Unit, modifier: Modifier = Modifier) {
    Column(modifier.width(width)) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            ClockFace()
            BoxWithConstraints(Modifier.weight(1f).padding(start = 12.dp, top = 2.dp), Alignment.CenterEnd) { BadgeLine(vm, maxWidth) }
        }
        Row(Modifier.padding(top = 6.dp).fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            DateLine(14.sp, short = width < RoomForWeekday)
            if (!vm.isDefaultHome && (width >= RoomForBoth || !vm.showsPods)) SetAsHome(onSetAsHome)
            Box(Modifier.weight(1f), Alignment.CenterEnd) { PodsLine(vm) }
        }
    }
}

/**
 * The large clock of a turned screen, with everything under it. [spill] puts the badges that did not fit on the
 * battery's line while they are open, where there is no list to hold them.
 */
@Composable
fun ClockColumn(vm: LauncherViewModel, width: Dp, spill: Boolean, modifier: Modifier = Modifier, onSetAsHome: (() -> Unit)? = null) {
    Column(modifier.width(width)) {
        ClockFace(clockScale(width))
        Row(Modifier.padding(top = 6.dp), verticalAlignment = Alignment.CenterVertically) {
            DateLine(16.sp)
            if (onSetAsHome != null && !vm.isDefaultHome) SetAsHome(onSetAsHome)
        }
        Line(vm.showsBadges) { BadgeLine(vm, width, Modifier.padding(top = 16.dp)) }
        val opening = waitingOpening(vm)
        val spilling = spill && opening.value > 0f
        Line(vm.showsPods || spill && vm.waitingOpen) {
            Box(Modifier.padding(top = 13.dp), Alignment.CenterStart) {
                PodsLine(vm, Modifier.graphicsLayer { alpha = if (spill) (1f - 2.5f * opening.value).coerceAtLeast(0f) else 1f })
                if (spilling) BadgeRest(vm, width, opening)
            }
        }
    }
}

/** Makes room for a line and closes it again. */
@Composable
private fun Line(shown: Boolean, content: @Composable () -> Unit) {
    AnimatedVisibility(
        shown,
        enter = expandVertically(tween(260)) + fadeIn(tween(260)),
        exit = shrinkVertically(tween(260)) + fadeOut(tween(160)),
    ) { content() }
}

@Composable
private fun SetAsHome(onClick: () -> Unit) = Link("Set as home", 14.sp, Modifier.padding(start = 12.dp), onClick = onClick)

private val DateText = DateTimeFormatter.ofPattern("EEEE, MMMM d", Locale.ENGLISH)
private val ShortDateText = DateTimeFormatter.ofPattern("EEE, MMMM d", Locale.ENGLISH)

@Composable
private fun DateLine(size: TextUnit, short: Boolean = false) {
    val now by rememberNow(60_000L)
    Txt(now.format(if (short) ShortDateText else DateText), size = size, color = LocalPalette.current.muted, lineHeight = 20.sp)
}
