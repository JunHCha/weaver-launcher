package io.github.junhcha.weaver.launcher.ui

import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.tween
import androidx.compose.animation.expandVertically
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.shrinkVertically
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Rect
import androidx.compose.ui.geometry.RoundRect
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.PathOperation
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.scale
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.onClick
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import io.github.junhcha.weaver.launcher.LauncherViewModel
import io.github.junhcha.weaver.launcher.pods.PodCharge
import io.github.junhcha.weaver.launcher.pods.PodsBattery
import io.github.junhcha.weaver.launcher.pods.PodsRepository
import io.github.junhcha.weaver.launcher.theme.Grotesk
import io.github.junhcha.weaver.launcher.theme.LocalPalette

private enum class Part(val label: String) { LEFT("Left"), RIGHT("Right"), CASE("Case"), WHOLE("AirPods") }

/** The line of numbers under the rings, with the gap above it. */
private val NumberRoom = 19.dp

/** Whether there is a battery to show, or access to it to offer. */
val LauncherViewModel.showsPods: Boolean get() = pods != null || offerPods

/** The rings beside the clock, as large as the room left there allows. */
@Composable
fun PodsBeside(vm: LauncherViewModel, height: Dp, modifier: Modifier = Modifier) {
    BoxWithConstraints(modifier.height(height), contentAlignment = Alignment.CenterEnd) {
        val gap = 12.dp
        val ring = minOf((maxWidth - gap * 2) / 3, height - NumberRoom, 48.dp)
        if (ring >= 22.dp) Appearing(vm) { PodsRings(vm, it, ring, Arrangement.End, Modifier.width(ring * 3 + gap * 2)) }
    }
}

/** The rings under a large clock, spread over the width of the switches below. */
@Composable
fun PodsBelow(vm: LauncherViewModel, ring: Dp, modifier: Modifier = Modifier) {
    Appearing(vm) { PodsRings(vm, it, ring, Arrangement.Start, modifier.fillMaxWidth()) }
}

/** Makes room for the rings and closes it again, and keeps the last reading on them while they go. */
@Composable
private fun Appearing(vm: LauncherViewModel, content: @Composable (PodsBattery?) -> Unit) {
    val last = remember { arrayOfNulls<PodsBattery>(1) }
    vm.pods?.let { last[0] = it }
    AnimatedVisibility(
        vm.showsPods,
        enter = expandVertically(tween(260)) + fadeIn(tween(260)),
        exit = shrinkVertically(tween(260)) + fadeOut(tween(160)),
    ) { content(vm.pods ?: last[0].takeIf { !vm.offerPods }) }
}

/**
 * The AirPods battery: a ring each for the left bud, the right bud and the case, with what it stands for drawn inside.
 * A part that does not report keeps its place, empty. AirPods Max have a single ring, placed by [alone]. Without access yet, all are empty and a tap asks for it.
 */
@Composable
private fun PodsRings(vm: LauncherViewModel, pods: PodsBattery?, ring: Dp, alone: Arrangement.Horizontal, modifier: Modifier) {
    val p = LocalPalette.current
    val permission = rememberLauncherForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) {
        vm.onPodsPermission()
    }
    val drawn = rememberTimeline(Unit, 1.1f)
    val parts = if (pods?.whole != null) {
        listOf(Part.WHOLE to pods.whole)
    } else {
        listOf(Part.LEFT to pods?.left, Part.RIGHT to pods?.right, Part.CASE to pods?.case)
    }
    val spoken = if (pods == null) {
        "Show AirPods battery"
    } else {
        "AirPods battery. " + parts.filter { it.second != null }.joinToString { (part, charge) ->
            "${part.label} ${charge!!.percent}%" + if (charge.charging) " charging" else ""
        }
    }
    val ask = { permission.launch(PodsRepository.PERMISSIONS) }
    Column(
        (if (pods == null) modifier.tap(onClick = ask) else modifier).clearAndSetSemantics {
            contentDescription = spoken
            if (pods == null) onClick { ask(); true }
        },
        horizontalAlignment = Alignment.CenterHorizontally,
    ) {
        Row(Modifier.fillMaxWidth(), horizontalArrangement = if (parts.size == 1) alone else Arrangement.SpaceBetween) {
            parts.forEachIndexed { i, (part, charge) ->
                Column(horizontalAlignment = Alignment.CenterHorizontally) {
                    Ring(part, charge, ring) { span(drawn.value, i * 0.12f, 0.7f) }
                    if (pods != null) Level(charge)
                }
            }
        }
        if (pods == null) {
            Box(Modifier.height(NumberRoom), contentAlignment = Alignment.BottomCenter) {
                Txt(
                    "Show battery",
                    Modifier.drawBehind {
                        drawLine(p.accent, Offset(0f, size.height), Offset(size.width, size.height), 1.dp.toPx())
                    },
                    size = 12.sp,
                    weight = FontWeight.Medium,
                    lineHeight = 15.sp,
                )
            }
        }
    }
}

/** A hairline circle with the charge drawn over it in a heavier stroke, clockwise from the top. Orange only when low. */
@Composable
private fun Ring(part: Part, charge: PodCharge?, size: Dp, drawn: () -> Float) {
    val p = LocalPalette.current
    val level by animateFloatAsState((charge?.percent ?: 0) / 100f, tween(500), label = "charge")
    Canvas(Modifier.size(size)) {
        val pen = 3.dp.toPx()
        val radius = (this.size.minDimension - pen) / 2
        drawCircle(p.ink.copy(alpha = if (charge == null) 0.3f else 0.45f), radius, style = Stroke(Hair.toPx()))
        val sweep = 360f * level * drawn()
        if (sweep > 0f) {
            drawArc(
                if (charge?.low == true) p.accent else p.ink,
                startAngle = -90f,
                sweepAngle = sweep,
                useCenter = false,
                topLeft = Offset(center.x - radius, center.y - radius),
                size = Size(radius * 2, radius * 2),
                style = Stroke(pen, cap = if (level < 1f) StrokeCap.Round else StrokeCap.Butt),
            )
        }
        drawPart(part, if (charge == null) p.ink.copy(alpha = 0.35f) else p.ink, this.size.minDimension * 0.54f)
    }
}

@Composable
private fun Level(charge: PodCharge?) {
    val p = LocalPalette.current
    Row(Modifier.height(NumberRoom).padding(top = 4.dp), verticalAlignment = Alignment.CenterVertically) {
        // As wide as the bolt after the number, which keeps the number in the middle under its ring.
        if (charge?.charging == true) Spacer(Modifier.width(8.dp))
        Txt(
            charge?.let { "${it.percent}" } ?: "–",
            size = 13.sp,
            weight = FontWeight.Medium,
            family = Grotesk,
            color = if (charge == null) p.muted else p.ink,
            lineHeight = 15.sp,
        )
        if (charge?.charging == true) {
            Canvas(Modifier.padding(start = 2.dp).size(6.dp, 10.dp)) {
                val bolt = Path().apply {
                    moveTo(size.width * 0.65f, 0f)
                    lineTo(0f, size.height * 0.58f)
                    lineTo(size.width, size.height * 0.42f)
                    lineTo(size.width * 0.35f, size.height)
                }
                drawPath(bolt, p.ink, style = Stroke(1.dp.toPx(), cap = StrokeCap.Round, join = StrokeJoin.Round))
            }
        }
    }
}

/** The part in the middle of its ring, [side] wide, drawn on the same 24 unit grid and with the same pen as [Glyph]. */
private fun DrawScope.drawPart(part: Part, color: Color, side: Float) {
    val u = side / 24f
    val o = Offset(center.x - side / 2, center.y - side / 2)
    val pen = Stroke(1.1.dp.toPx(), cap = StrokeCap.Round, join = StrokeJoin.Round)
    fun box(l: Float, t: Float, r: Float, b: Float) = Rect(o.x + l * u, o.y + t * u, o.x + r * u, o.y + b * u)
    fun rounded(rect: Rect, radius: Float) = Path().apply { addRoundRect(RoundRect(rect, CornerRadius(radius * u))) }
    fun bud() {
        val head = Path().apply { addOval(box(3.2f, 1.5f, 15.6f, 12.7f)) }
        val stem = rounded(box(11.2f, 3.4f, 16.2f, 22.5f), 2.5f)
        drawPath(Path.combine(PathOperation.Union, head, stem), color, style = pen)
        drawLine(color, Offset(o.x + 6.9f * u, o.y + 5.4f * u), Offset(o.x + 6.9f * u, o.y + 8.8f * u), pen.width, StrokeCap.Round)
    }
    when (part) {
        Part.LEFT -> bud()
        Part.RIGHT -> scale(-1f, 1f) { bud() }
        Part.CASE -> {
            val case = box(2f, 4.5f, 22f, 19.5f)
            drawPath(rounded(case, 6.2f), color, style = pen)
            val lid = o.y + 9.8f * u
            drawLine(color, Offset(case.left, lid), Offset(case.right, lid), pen.width)
            drawCircle(color, 1f * u, Offset(center.x, o.y + 13.6f * u))
        }
        Part.WHOLE -> {
            val band = box(4.2f, 3f, 19.8f, 18.6f)
            drawArc(color, 180f, 180f, false, band.topLeft, band.size, style = pen)
            drawPath(rounded(box(2f, 11f, 7f, 20.5f), 2.4f), color, style = pen)
            drawPath(rounded(box(17f, 11f, 22f, 20.5f), 2.4f), color, style = pen)
        }
    }
}
