package io.github.junhcha.weaver.launcher.ui

import androidx.compose.animation.core.FastOutSlowInEasing
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.Image
import androidx.compose.foundation.border
import androidx.compose.foundation.gestures.detectTapGestures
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
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.onClick
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.TextUnit
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import io.github.junhcha.weaver.launcher.LauncherViewModel
import io.github.junhcha.weaver.launcher.notices.Waiting
import io.github.junhcha.weaver.launcher.theme.Grotesk
import io.github.junhcha.weaver.launcher.theme.LocalPalette

val BellSize = 16.dp

private val IconSize = 20.dp
private val IconGap = 4.dp
private val MarkGap = 11.dp
private val NumberSize = 12.sp

/** Widest digit of [NumberSize], to tell how many icons fit before drawing them. */
private val DigitWidth = 7.8.sp

private fun count(n: Int) = if (n > 99) "99+" else "$n"

private fun spoken(count: Int) = "$count notification" + if (count == 1) "" else "s"

/** How far the icons on [WaitingIcons] are out, from 0 to 1. Read while drawing, so that only that is redone on the way. */
@Composable
fun waitingOpening(vm: LauncherViewModel): State<Float> =
    animateFloatAsState(if (vm.waitingOpen) 1f else 0f, tween(320, easing = FastOutSlowInEasing), label = "waiting")

/**
 * A bell and how many apps have something waiting: as many as a tap leads to. Not a sum of their notifications, which a
 * single busy messenger would keep past 99 for good.
 */
@Composable
fun BellMark(vm: LauncherViewModel, modifier: Modifier = Modifier, numberAlpha: () -> Float = { 1f }, onClick: () -> Unit) {
    val apps = vm.waiting.size
    Row(
        modifier.tap(onClick = onClick).clearAndSetSemantics {
            contentDescription = if (apps == 1) "1 app with notifications" else "$apps apps with notifications"
            onClick(label = "Show the apps") { onClick(); true }
        },
        horizontalArrangement = Arrangement.spacedBy(6.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Bell()
        Box(Modifier.graphicsLayer { alpha = numberAlpha() }) { Number("$apps", 15.sp) }
    }
}

@Composable
private fun Bell() {
    val color = LocalPalette.current.ink
    Canvas(Modifier.size(BellSize)) {
        val u = size.width / 24f
        val pen = Stroke(1.3.dp.toPx(), cap = StrokeCap.Round, join = StrokeJoin.Round)
        val bell = Path().apply {
            moveTo(4f * u, 18f * u)
            quadraticTo(6.5f * u, 15.5f * u, 6.5f * u, 10f * u)
            cubicTo(6.5f * u, 2.6f * u, 17.5f * u, 2.6f * u, 17.5f * u, 10f * u)
            quadraticTo(17.5f * u, 15.5f * u, 20f * u, 18f * u)
            close()
        }
        drawPath(bell, color, style = pen)
        drawLine(color, Offset(10.4f * u, 21.6f * u), Offset(13.6f * u, 21.6f * u), pen.width, StrokeCap.Round)
    }
}

/** How many icons with these [counts] fit in [room], leaving space for the "+3" that counts the others. */
internal fun iconsThatFit(counts: List<Int>, room: Float, digit: Float): Int {
    fun width(n: Int) = (0 until n).sumOf { (IconSize + IconGap).value + count(counts[it]).length * digit.toDouble() } + (n - 1).coerceAtLeast(0) * MarkGap.value
    if (width(counts.size) <= room) return counts.size
    return (counts.size - 1 downTo 1).firstOrNull { n -> width(n) + MarkGap.value + (1 + "${counts.size - n}".length) * digit <= room } ?: 0
}

/**
 * The apps with notifications waiting on one line, the most first, for the screen that has no list to put them in: each
 * icon with its number beside it. A tap opens the app.
 */
@Composable
fun WaitingIcons(vm: LauncherViewModel, room: Dp, opening: State<Float>, modifier: Modifier = Modifier) {
    val waiting = vm.waiting
    val digit = with(LocalDensity.current) { DigitWidth.toDp().value }
    val shown = remember(waiting, room, digit) { iconsThatFit(waiting.map { it.count }, room.value, digit) }
    Row(
        // Keeps a tap between two icons from reaching what lies under them.
        modifier.width(room).pointerInput(Unit) { detectTapGestures { } },
        horizontalArrangement = Arrangement.spacedBy(MarkGap),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        waiting.take(shown).forEachIndexed { i, it ->
            val open = { vm.launch(it.app) }
            Row(
                Modifier
                    .graphicsLayer {
                        val t = (opening.value * 1.6f - i * 0.12f).coerceIn(0f, 1f)
                        alpha = t
                        translationX = -8.dp.toPx() * (1f - t)
                    }
                    .tap(onClick = open)
                    .clearAndSetSemantics {
                        contentDescription = "${it.app.label}, ${spoken(it.count)}"
                        onClick { open(); true }
                    },
                horizontalArrangement = Arrangement.spacedBy(IconGap),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                InkIcon(vm, it)
                Number(count(it.count))
            }
        }
        if (waiting.size > shown) {
            Box(Modifier.graphicsLayer { alpha = opening.value }.clearAndSetSemantics { contentDescription = "${waiting.size - shown} more apps" }) {
                Number("+${waiting.size - shown}", color = LocalPalette.current.muted)
            }
        }
    }
}

/** The icon and the number at the end of an app's row in the list, the numbers in one column. */
@Composable
fun WaitingEnd(vm: LauncherViewModel, waiting: Waiting) {
    Row(
        Modifier.clearAndSetSemantics { contentDescription = spoken(waiting.count) },
        verticalAlignment = Alignment.CenterVertically,
    ) {
        InkIcon(vm, waiting)
        Box(Modifier.width(with(LocalDensity.current) { 26.sp.toDp() }), Alignment.CenterEnd) { Number(count(waiting.count), 13.sp) }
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
