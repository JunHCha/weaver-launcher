package io.github.junhcha.weaver.launcher.ui

import android.provider.Settings
import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.AnimationVector1D
import androidx.compose.animation.core.CubicBezierEasing
import androidx.compose.animation.core.Easing
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.text.BasicText
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.draw.drawWithContent
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.BlendMode
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.CompositingStrategy
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.TextUnit
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import io.github.junhcha.weaver.launcher.theme.Inter
import io.github.junhcha.weaver.launcher.theme.LocalPalette

/** The one line weight of the launcher. */
val Hair = 0.5.dp

@Composable
fun Txt(
    text: String,
    modifier: Modifier = Modifier,
    size: TextUnit = 14.sp,
    weight: FontWeight = FontWeight.Normal,
    color: Color = LocalPalette.current.ink,
    family: FontFamily = Inter,
    spacing: TextUnit = TextUnit.Unspecified,
    lineHeight: TextUnit = TextUnit.Unspecified,
    overflow: TextOverflow = TextOverflow.Ellipsis,
) {
    BasicText(
        text = text,
        modifier = modifier,
        style = TextStyle(
            color = color,
            fontSize = size,
            fontWeight = weight,
            fontFamily = family,
            letterSpacing = spacing,
            lineHeight = lineHeight,
        ),
        maxLines = 1,
        overflow = overflow,
        softWrap = overflow != TextOverflow.Clip,
    )
}

/** A plain tap target. The launcher shows no press ripple. */
fun Modifier.tap(enabled: Boolean = true, onClick: () -> Unit): Modifier =
    clickable(interactionSource = null, indication = null, enabled = enabled, onClick = onClick)

/** Something to tap in a line of text, underlined in orange. */
@Composable
fun Link(text: String, size: TextUnit, modifier: Modifier = Modifier, spoken: String = text, onClick: () -> Unit) {
    val p = LocalPalette.current
    Txt(
        text,
        modifier
            .drawBehind { drawLine(p.accent, Offset(0f, this.size.height), Offset(this.size.width, this.size.height), 1.dp.toPx()) }
            .tap(onClick = onClick)
            .semantics { contentDescription = spoken },
        size = size,
        weight = FontWeight.Medium,
    )
}

enum class Glyph { LEFT, RIGHT, DOWN, CLOSE, SEARCH }

/** Thin stroked icons on a 24 unit grid, drawn with the same pen as the rest of the screen. */
@Composable
fun Icon(glyph: Glyph, modifier: Modifier = Modifier, size: Dp = 18.dp, color: Color = LocalPalette.current.ink) {
    Canvas(modifier.size(size)) { drawGlyph(glyph, color, 1f) }
}

fun DrawScope.drawGlyph(glyph: Glyph, color: Color, progress: Float) {
    val u = size.minDimension / 24f
    val stroke = 1.25f * u
    fun line(x1: Float, y1: Float, x2: Float, y2: Float) =
        drawLine(color, Offset(x1 * u, y1 * u), Offset(x2 * u, y2 * u), stroke, StrokeCap.Round)
    when (glyph) {
        Glyph.LEFT -> {
            line(15f, 5f, 8f, 12f)
            line(8f, 12f, 15f, 19f)
        }
        Glyph.RIGHT -> {
            line(9f, 5f, 16f, 12f)
            line(16f, 12f, 9f, 19f)
        }
        Glyph.DOWN -> {
            line(5f, 9f, 12f, 16f)
            line(12f, 16f, 19f, 9f)
        }
        Glyph.CLOSE -> {
            line(6f, 6f, 18f, 18f)
            line(18f, 6f, 6f, 18f)
        }
        Glyph.SEARCH -> {
            // Drawn like a pen stroke: the ring first, then the handle.
            val ring = (progress / 0.8f).coerceIn(0f, 1f)
            val handle = ((progress - 0.8f) / 0.2f).coerceIn(0f, 1f)
            drawArc(
                color = color,
                startAngle = -90f,
                sweepAngle = 360f * ring,
                useCenter = false,
                topLeft = Offset(4f * u, 4f * u),
                size = androidx.compose.ui.geometry.Size(14f * u, 14f * u),
                style = Stroke(stroke, cap = StrokeCap.Round),
            )
            if (handle > 0f) line(16.4f, 16.4f, 16.4f + 3.6f * handle, 16.4f + 3.6f * handle)
        }
    }
}

/** The easing of every drawn line: quick start, long settle. */
val DraftEase: Easing = CubicBezierEasing(0.2f, 0.7f, 0.2f, 1f)

/** Progress 0..1 of one stroke on a timeline measured in seconds. */
fun span(t: Float, delay: Float, duration: Float, easing: Easing = DraftEase): Float =
    if (duration <= 0f) 1f else easing.transform(((t - delay) / duration).coerceIn(0f, 1f))

private const val SETTLED = 1000f

@Composable
fun reducedMotion(): Boolean {
    val resolver = LocalContext.current.contentResolver
    return remember { Settings.Global.getFloat(resolver, Settings.Global.ANIMATOR_DURATION_SCALE, 1f) == 0f }
}

/**
 * A clock in seconds that restarts whenever [key] changes and stops after [seconds].
 * Strokes read it through [span]. With animations turned off it starts settled.
 */
@Composable
fun rememberTimeline(key: Any?, seconds: Float, enabled: Boolean = true): Animatable<Float, AnimationVector1D> {
    val still = reducedMotion() || !enabled
    val clock = remember(key) { Animatable(if (still) SETTLED else 0f) }
    LaunchedEffect(clock) {
        if (!still) clock.animateTo(seconds, tween((seconds * 1000).toInt(), easing = LinearEasing))
    }
    return clock
}

/** Fades the content out toward the top and bottom edge, so a scrolling list has no hard cut. */
fun Modifier.fadeEdges(top: Dp, bottom: Dp): Modifier = this
    .graphicsLayer { compositingStrategy = CompositingStrategy.Offscreen }
    .drawWithContent {
        drawContent()
        val h = size.height
        if (h <= 0f) return@drawWithContent
        drawRect(
            brush = Brush.verticalGradient(
                0f to Color.Transparent,
                (top.toPx() / h).coerceIn(0f, 0.5f) to Color.Black,
                (1f - bottom.toPx() / h).coerceIn(0.5f, 1f) to Color.Black,
                1f to Color.Transparent,
            ),
            blendMode = BlendMode.DstIn,
        )
    }
