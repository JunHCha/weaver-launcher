package io.github.junhcha.weaver.launcher.ui

import androidx.compose.animation.core.FastOutSlowInEasing
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.Image
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.State
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ColorFilter
import androidx.compose.ui.graphics.ColorMatrix
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.graphics.lerp
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.onClick
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.TextUnit
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import io.github.junhcha.weaver.launcher.BADGES_SHOWN
import io.github.junhcha.weaver.launcher.LauncherViewModel
import io.github.junhcha.weaver.launcher.notices.Waiting
import io.github.junhcha.weaver.launcher.theme.Grotesk
import io.github.junhcha.weaver.launcher.theme.LocalPalette

private val IconSize = 20.dp
private val IconGap = 4.dp
private val BadgeGap = 11.dp
private val PlusSize = 8.dp
private val NumberSize = 12.sp

/** Widest digit of [NumberSize], to tell how many badges fit before drawing them. */
private val DigitWidth = 7.8.sp

/** Whether there are badges to show, or access to them to offer. */
val LauncherViewModel.showsBadges: Boolean get() = waiting.isNotEmpty() || offerBadges

/** How far the full list is open, from 0 to 1. Read while drawing or measuring, so that only that is redone on the way. */
@Composable
fun waitingOpening(vm: LauncherViewModel): State<Float> =
    animateFloatAsState(if (vm.waitingOpen) 1f else 0f, tween(320, easing = FastOutSlowInEasing), label = "waiting")

private fun count(n: Int) = if (n > 99) "99+" else "$n"

private fun spoken(waiting: Waiting) = "${waiting.app.label}, ${waiting.count} notification" + if (waiting.count == 1) "" else "s"

/**
 * How many of the badges with these [counts] get an icon of their own in [room], the rest being counted as "+3".
 * One more than [BADGES_SHOWN] is let in when it is the last: "+1" would take its place and say less.
 */
internal fun badgesThatFit(counts: List<Int>, room: Float, digit: Float): Int {
    fun width(n: Int) = (0 until n).sumOf { (IconSize + IconGap).value + count(counts[it]).length * digit.toDouble() } + (n - 1).coerceAtLeast(0) * BadgeGap.value
    if (counts.size <= BADGES_SHOWN + 1 && width(counts.size) <= room) return counts.size
    return (minOf(BADGES_SHOWN, counts.size - 1) downTo 1).firstOrNull { n ->
        width(n) + BadgeGap.value + PlusSize.value + 2 + "${counts.size - n}".length * digit <= room
    } ?: 0
}

@Composable
private fun fitting(waiting: List<Waiting>, room: Dp): Int {
    val digit = with(LocalDensity.current) { DigitWidth.toDp().value }
    return remember(waiting, room, digit) { badgesThatFit(waiting.map { it.count }, room.value, digit) }
}

/**
 * Apps with notifications waiting, the most first: each icon with its number beside it. A tap opens the app; the "+3"
 * after them opens the rest and turns into a cross. Without access yet, one link asks for it.
 */
@Composable
fun BadgeLine(vm: LauncherViewModel, room: Dp, modifier: Modifier = Modifier) {
    if (vm.offerBadges) {
        Link("Show badges", 12.sp, modifier, spoken = "Show notification badges", onClick = vm::askForBadges)
        return
    }
    val waiting = vm.waiting
    if (waiting.isEmpty()) return
    val shown = fitting(waiting, room)
    Row(modifier, horizontalArrangement = Arrangement.spacedBy(BadgeGap), verticalAlignment = Alignment.CenterVertically) {
        waiting.take(shown).forEach { BadgeMark(vm, it) }
        val more = waiting.size - shown
        if (more > 0 || vm.waitingOpen) More(more, waiting.size, vm.waitingOpen, waitingOpening(vm), vm::toggleWaiting)
    }
}

/** The badges that did not fit on [BadgeLine], for the screen that has no list to put them in. */
@Composable
fun BadgeRest(vm: LauncherViewModel, room: Dp, opening: State<Float>, modifier: Modifier = Modifier) {
    val waiting = vm.waiting
    val rest = waiting.drop(fitting(waiting, room))
    val shown = fitting(rest, room)
    Row(modifier, horizontalArrangement = Arrangement.spacedBy(BadgeGap), verticalAlignment = Alignment.CenterVertically) {
        rest.take(shown).forEachIndexed { i, it ->
            BadgeMark(
                vm,
                it,
                Modifier.graphicsLayer {
                    val t = (opening.value * 1.5f - i * 0.18f).coerceIn(0f, 1f)
                    alpha = t
                    translationY = -10.dp.toPx() * (1f - t)
                },
            )
        }
        if (rest.size > shown) Number("+${rest.size - shown}", color = LocalPalette.current.muted)
    }
}

@Composable
private fun BadgeMark(vm: LauncherViewModel, waiting: Waiting, modifier: Modifier = Modifier) {
    val open = { vm.launch(waiting.app) }
    Row(
        modifier.tap(onClick = open).clearAndSetSemantics {
            contentDescription = spoken(waiting)
            onClick { open(); true }
        },
        horizontalArrangement = Arrangement.spacedBy(IconGap),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        InkIcon(vm, waiting)
        Number(count(waiting.count))
    }
}

/** The icon and the number at the end of an app's row in the list, the numbers in one column. */
@Composable
fun BadgeEnd(vm: LauncherViewModel, waiting: Waiting) {
    Row(
        Modifier.clearAndSetSemantics { contentDescription = "${waiting.count} notification" + if (waiting.count == 1) "" else "s" },
        verticalAlignment = Alignment.CenterVertically,
    ) {
        InkIcon(vm, waiting)
        Box(Modifier.width(with(LocalDensity.current) { 26.sp.toDp() }), Alignment.CenterEnd) { Number(count(waiting.count), 13.sp) }
    }
}

/** "+3", or a cross while the rest is open: the plus rolls over and the number fades. */
@Composable
private fun More(more: Int, all: Int, open: Boolean, opening: State<Float>, onClick: () -> Unit) {
    val p = LocalPalette.current
    Row(
        Modifier.tap(onClick = onClick).clearAndSetSemantics {
            contentDescription = if (open) "Close the list of notifications" else "Show all $all apps with notifications"
            onClick { onClick(); true }
        },
        horizontalArrangement = Arrangement.spacedBy(2.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        // The cross ends up where the number was, flush with what is below it.
        val aside = with(LocalDensity.current) { (DigitWidth.toDp() * "$more".length + 2.dp) }
        Canvas(
            Modifier.size(PlusSize).graphicsLayer {
                val t = opening.value
                rotationZ = 135f * t
                scaleX = 1f + 0.35f * t
                scaleY = scaleX
                translationX = if (more > 0) aside.toPx() * t else 0f
            },
        ) {
            val color = lerp(p.muted, p.ink, opening.value)
            val arm = 3.2.dp.toPx()
            drawLine(color, Offset(center.x - arm, center.y), Offset(center.x + arm, center.y), 1.2.dp.toPx(), StrokeCap.Round)
            drawLine(color, Offset(center.x, center.y - arm), Offset(center.x, center.y + arm), 1.2.dp.toPx(), StrokeCap.Round)
        }
        if (more > 0) {
            Box(Modifier.graphicsLayer { alpha = (1f - 2f * opening.value).coerceAtLeast(0f) }) { Number("$more", color = p.muted) }
        }
    }
}

@Composable
private fun Number(text: String, size: TextUnit = NumberSize, color: Color = LocalPalette.current.ink) =
    Txt(text, size = size, weight = FontWeight.Medium, family = Grotesk, color = color, lineHeight = size * 1.2f)

/** The app's own icon with the color taken out, so that paper, ink and the one orange stay the only tones. */
@Composable
private fun InkIcon(vm: LauncherViewModel, waiting: Waiting) {
    val p = LocalPalette.current
    val shape = RoundedCornerShape(IconSize * 0.32f)
    val modifier = Modifier.size(IconSize).clip(shape).border(Hair, p.ink.copy(alpha = 0.28f), shape)
    val icon = vm.iconOf(waiting.app)
    if (icon != null) {
        Image(icon, null, modifier, colorFilter = if (p.dark) InkOnDark else InkOnLight)
    } else {
        Box(modifier, Alignment.Center) { Number(waiting.app.label.take(1).uppercase(), 11.sp) }
    }
}

/** Gray, and pulled toward the middle: an icon weighs as much as a word beside it, not more. */
private fun ink(contrast: Float, lift: Float): ColorFilter {
    val matrix = ColorMatrix().apply { setToSaturation(0f) }
    for (row in 0..2) {
        for (col in 0..2) matrix[row, col] *= contrast
        matrix[row, 4] = lift
    }
    return ColorFilter.colorMatrix(matrix)
}

private val InkOnLight = ink(contrast = 0.8f, lift = 30f)
private val InkOnDark = ink(contrast = 0.74f, lift = 26f)
