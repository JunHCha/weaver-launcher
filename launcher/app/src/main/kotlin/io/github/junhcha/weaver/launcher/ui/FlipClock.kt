package io.github.junhcha.weaver.launcher.ui

import android.content.Intent
import android.provider.AlarmClock
import android.text.format.DateFormat
import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.CubicBezierEasing
import androidx.compose.animation.core.tween
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.State
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.clipRect
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.text.TextLayoutResult
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.drawText
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.rememberTextMeasurer
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.em
import androidx.compose.ui.unit.sp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import io.github.junhcha.weaver.launcher.theme.Grotesk
import io.github.junhcha.weaver.launcher.theme.LocalPalette
import java.time.LocalDateTime
import kotlinx.coroutines.delay

/** The time, renewed every [stepMillis] on the step, and only while the launcher is on screen. */
@Composable
fun rememberNow(stepMillis: Long): State<LocalDateTime> {
    val owner = LocalLifecycleOwner.current
    return produceState(LocalDateTime.now(), owner, stepMillis) {
        owner.lifecycle.repeatOnLifecycle(Lifecycle.State.STARTED) {
            while (true) {
                value = LocalDateTime.now()
                delay(stepMillis - System.currentTimeMillis() % stepMillis + 5L)
            }
        }
    }
}

/** The clock: hours and minutes as plain large digits, and beside them the seconds on small cards that turn over. */
@Composable
fun ClockFace(scale: Float = 1f) {
    val p = LocalPalette.current
    val context = LocalContext.current
    val now by rememberNow(1_000L)
    val full = DateFormat.is24HourFormat(context)
    val hh = if (full) "%02d".format(now.hour) else ((now.hour + 11) % 12 + 1).toString()
    val mm = "%02d".format(now.minute)
    val ss = "%02d".format(now.second)
    Row(
        Modifier
            .clearAndSetSemantics { contentDescription = "$hh:$mm" }
            .tap {
                try {
                    context.startActivity(Intent(AlarmClock.ACTION_SHOW_ALARMS).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                } catch (_: Exception) {
                }
            },
        verticalAlignment = Alignment.Bottom,
    ) {
        Digits(hh, scale)
        // Two drawn dots, so the colon sits level with the digits in any font size.
        Column(
            Modifier.padding(start = 5.5.dp * scale, end = 4.dp * scale).align(Alignment.CenterVertically),
            verticalArrangement = Arrangement.spacedBy(9.5.dp * scale),
        ) {
            repeat(2) { Box(Modifier.size(5.5.dp * scale).background(p.accent, CircleShape)) }
        }
        Digits(mm, scale)
        // Lifted so the cards stand on the same line as the digits.
        SecondCards(ss, secondScale(scale), Modifier.padding(bottom = 13.dp * scale))
    }
}

/** The seconds grow half as fast as the digits, so they stay the small part of a large clock. */
private fun secondScale(scale: Float) = 1f + (scale - 1f) / 2f

/**
 * How far [ClockFace] can grow with its seconds still beside it in [width]. It holds from one minute to the next.
 * With [fill] a one-digit hour uses the room of the missing digit; otherwise the size is the same all day.
 */
@Composable
fun clockScale(width: Dp, fill: Boolean): Float {
    val measurer = rememberTextMeasurer()
    val density = LocalDensity.current
    val now by rememberNow(60_000L)
    val hour = if (fill && !DateFormat.is24HourFormat(LocalContext.current) && (now.hour + 11) % 12 < 9) 1 else 2
    return remember(width, density, measurer, hour) {
        // Zeros are the widest digits.
        fun zeros(n: Int) = with(density) { measurer.measure("0".repeat(n), DigitStyle).size.width.toDp() }
        val digits = zeros(hour) + zeros(2) + 15.dp
        // digits * s + SecondsWidth * (1 + s) / 2 = width
        ((width - SecondsWidth / 2) / (digits + SecondsWidth / 2)).coerceIn(1f, 2.4f)
    }
}

@Composable
private fun SecondCards(digits: String, scale: Float, modifier: Modifier = Modifier) {
    Row(modifier.padding(start = 9.dp * scale), horizontalArrangement = Arrangement.spacedBy(2.dp * scale)) {
        digits.forEach { FlipCard(it, 15.dp * scale, 23.dp * scale, 18.dp * scale) }
    }
}

/** Two cards, the gap between them and the gap before them. */
private val SecondsWidth = 41.dp

@Composable
private fun Digits(text: String, scale: Float) {
    Txt(text, size = 48.sp * scale, weight = FontWeight.Medium, family = Grotesk, spacing = (-0.04).em, lineHeight = 48.sp * scale)
}

private val DigitStyle = TextStyle(fontSize = 48.sp, fontWeight = FontWeight.Medium, fontFamily = Grotesk, letterSpacing = (-0.04).em)

/**
 * One digit on a card split across the middle. When [digit] changes, the upper half falls forward over
 * the hinge and lands as the lower half of the new digit.
 */
@Composable
private fun FlipCard(digit: Char, width: Dp, height: Dp, text: Dp) {
    val p = LocalPalette.current
    val measurer = rememberTextMeasurer()
    val fontSize = with(LocalDensity.current) { text.toSp() }
    val style = remember(fontSize, p) { TextStyle(color = p.ink, fontSize = fontSize, fontFamily = Grotesk, fontWeight = FontWeight.Medium) }
    var from by remember { mutableStateOf(digit) }
    var to by remember { mutableStateOf(digit) }
    val turn = remember { Animatable(1f) }
    LaunchedEffect(digit) {
        if (digit == to) return@LaunchedEffect
        from = to
        to = digit
        turn.snapTo(0f)
        turn.animateTo(1f, tween(420, easing = Fall))
    }
    val old = remember(from, style) { measurer.measure(from.toString(), style) }
    val new = remember(to, style) { measurer.measure(to.toString(), style) }

    fun DrawScope.half(layout: TextLayoutResult, upper: Boolean, shade: Float) {
        val mid = size.height / 2
        clipRect(top = if (upper) 0f else mid, bottom = if (upper) mid else size.height) {
            val round = CornerRadius(size.width * 0.14f)
            drawRoundRect(Brush.verticalGradient(listOf(p.capTop, p.capBottom)), cornerRadius = round)
            drawRoundRect(p.ink.copy(alpha = 0.3f), cornerRadius = round, style = Stroke(Hair.toPx()))
            // Centered on the drawn digit, not on its line box, so the hinge cuts every digit in the middle.
            val ink = layout.getPathForRange(0, 1).getBounds()
            val top = (size.height - layout.size.height) / 2 - if (ink.isEmpty) 0f else ink.center.y - layout.size.height / 2f
            drawText(layout, topLeft = Offset((size.width - layout.size.width) / 2, top))
            if (shade > 0f) drawRoundRect(Color.Black.copy(alpha = shade), cornerRadius = round)
        }
    }

    Box(
        Modifier.size(width, height).drawBehind {
            val t = turn.value
            half(new, upper = true, shade = 0.16f * (1f - (t * 2f).coerceAtMost(1f)))
            half(if (t < 1f) old else new, upper = false, shade = if (t < 1f) 0.12f * t else 0f)
        },
    ) {
        // The falling flap. It hinges on the middle line, so each half of the turn draws one half of the card.
        Box(
            Modifier
                .matchParentSize()
                .graphicsLayer {
                    val t = turn.value
                    alpha = if (t < 1f) 1f else 0f
                    cameraDistance = 14f * density
                    rotationX = if (t < 0.5f) -180f * t else 180f * (1f - t)
                }
                .drawBehind {
                    val t = turn.value
                    if (t < 0.5f) half(old, upper = true, shade = 0.2f * t * 2f) else half(new, upper = false, shade = 0.2f * (1f - t) * 2f)
                },
        )
        // The gap between the halves.
        Box(
            Modifier.matchParentSize().drawBehind {
                val gap = 1.dp.toPx()
                drawRect(p.paper, Offset(0f, (size.height - gap) / 2), Size(size.width, gap))
            },
        )
    }
}

/** Slow to let go, quick to land. */
private val Fall = CubicBezierEasing(0.45f, 0f, 0.75f, 0.9f)
