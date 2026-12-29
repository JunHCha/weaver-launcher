package io.github.junhcha.weaver.launcher.ui

import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.EnterTransition
import androidx.compose.animation.ExitTransition
import androidx.compose.animation.core.tween
import androidx.compose.animation.expandHorizontally
import androidx.compose.animation.expandVertically
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.shrinkHorizontally
import androidx.compose.animation.shrinkVertically
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.runtime.Composable
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.semantics.clearAndSetSemantics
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

/**
 * The clock over a list. What the phone has to say stands at the far end of its two lines: the notifications, then the
 * battery. [bell] is false while the notifications themselves are in view.
 */
@Composable
fun ClockHead(vm: LauncherViewModel, width: Dp, bell: Boolean, onBell: () -> Unit, onSetAsHome: () -> Unit, modifier: Modifier = Modifier) {
    Column(modifier.width(width)) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            ClockFace()
            Box(Modifier.weight(1f).padding(start = 12.dp, top = 2.dp), Alignment.CenterEnd) {
                if (vm.offerNotices) {
                    NoticesOffer(vm)
                } else {
                    BellSpot(vm.waiting.isNotEmpty() && bell, fadeIn(tween(200)), fadeOut(tween(140))) { BellMark(vm, onClick = onBell) }
                }
            }
        }
        Row(Modifier.padding(top = 6.dp).fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            DateLine(14.sp, short = width < RoomForWeekday)
            if (!vm.isDefaultHome && (width >= RoomForBoth || !vm.showsPods)) SetAsHome(onSetAsHome)
            Box(Modifier.weight(1f), Alignment.CenterEnd) { PodsLine(vm) }
        }
    }
}

/**
 * The large clock of a turned screen. The notifications and the battery share one line under the date. Where there is no
 * list for the bell to lead to, [icons] puts the apps on this same line while they are open.
 */
@Composable
fun ClockColumn(
    vm: LauncherViewModel,
    width: Dp,
    bell: Boolean,
    onBell: () -> Unit,
    modifier: Modifier = Modifier,
    icons: Boolean = false,
    onSetAsHome: (() -> Unit)? = null,
) {
    val opening = waitingOpening(vm)
    val opened by remember(opening) { derivedStateOf { icons && opening.value > 0f } }
    val aside = { if (icons) (1f - 2.5f * opening.value).coerceAtLeast(0f) else 1f }
    Column(modifier.width(width)) {
        ClockFace(clockScale(width))
        Row(Modifier.padding(top = 6.dp), verticalAlignment = Alignment.CenterVertically) {
            DateLine(16.sp)
            if (onSetAsHome != null && !vm.isDefaultHome) SetAsHome(onSetAsHome)
        }
        Line(vm.waiting.isNotEmpty() || vm.offerNotices || vm.showsPods) {
            Box(Modifier.padding(top = 16.dp).heightIn(min = 20.dp), Alignment.CenterStart) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    if (vm.offerNotices) NoticesOffer(vm, Modifier.padding(end = 18.dp))
                    BellSpot(
                        vm.waiting.isNotEmpty() && bell,
                        expandHorizontally(tween(260), clip = false) + fadeIn(tween(260)),
                        shrinkHorizontally(tween(260), clip = false) + fadeOut(tween(140)),
                    ) { BellMark(vm, Modifier.padding(end = 18.dp), aside, onBell) }
                    PodsLine(vm, Modifier.graphicsLayer { alpha = aside() }.then(if (opened) Modifier.clearAndSetSemantics { } else Modifier))
                }
                if (opened) WaitingIcons(vm, width - BellSize - 14.dp, opening, Modifier.padding(start = BellSize + 14.dp))
            }
        }
    }
}

@Composable
private fun BellSpot(shown: Boolean, enter: EnterTransition, exit: ExitTransition, content: @Composable () -> Unit) =
    AnimatedVisibility(shown, enter = enter, exit = exit) { content() }

/** Without access yet, one link asks for it. */
@Composable
private fun NoticesOffer(vm: LauncherViewModel, modifier: Modifier = Modifier) =
    Link("Show notifications", 12.sp, modifier, onClick = vm::askForNotices)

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
