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
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.height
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
import androidx.compose.ui.graphics.drawscope.rotate
import androidx.compose.ui.graphics.drawscope.scale
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.onClick
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import io.github.junhcha.weaver.launcher.LauncherViewModel
import io.github.junhcha.weaver.launcher.pods.PodCharge
import io.github.junhcha.weaver.launcher.pods.PodsBattery
import io.github.junhcha.weaver.launcher.pods.PodsRepository
import io.github.junhcha.weaver.launcher.theme.Grotesk
import io.github.junhcha.weaver.launcher.theme.LocalPalette

private enum class Part(val label: String) { LEFT("Left"), RIGHT("Right"), CASE("Case"), WHOLE("AirPods") }

private val RingSize = 26.dp
private val RingGap = 9.dp

/** The line of numbers under the rings, with the gap above it. */
private val NumberRoom = 15.dp

/** Whether there is a battery to show, or access to it to offer. */
val LauncherViewModel.showsPods: Boolean get() = pods != null || offerPods

/** The AirPods battery as one small group of rings, the same size wherever it stands. */
@Composable
fun PodsCharge(vm: LauncherViewModel, modifier: Modifier = Modifier) {
    Appearing(vm) { PodsRings(vm, it, modifier) }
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
 * A part that does not report keeps its place, empty. AirPods Max have a single ring. Without access yet, all are empty and a tap asks for it.
 */
@Composable
private fun PodsRings(vm: LauncherViewModel, pods: PodsBattery?, modifier: Modifier) {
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
        Row(horizontalArrangement = Arrangement.spacedBy(RingGap)) {
            parts.forEachIndexed { i, (part, charge) ->
                Column(Modifier.width(RingSize), horizontalAlignment = Alignment.CenterHorizontally) {
                    Ring(part, charge) { span(drawn.value, i * 0.12f, 0.7f) }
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
                    size = 11.sp,
                    weight = FontWeight.Medium,
                    lineHeight = 13.sp,
                )
            }
        }
    }
}

/** A hairline circle with the charge drawn over it in a heavier stroke, clockwise from the top. Orange only when low. */
@Composable
private fun Ring(part: Part, charge: PodCharge?, drawn: () -> Float) {
    val p = LocalPalette.current
    val level by animateFloatAsState((charge?.percent ?: 0) / 100f, tween(500), label = "charge")
    Canvas(Modifier.size(RingSize)) {
        val pen = 1.75.dp.toPx()
        val radius = (size.minDimension - pen) / 2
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
        drawPart(part, if (charge == null) p.ink.copy(alpha = 0.3f) else p.ink, size.minDimension * 0.52f)
    }
}

@Composable
private fun Level(charge: PodCharge?) {
    val p = LocalPalette.current
    // Centered on the number alone: the bolt hangs beside it.
    Box(Modifier.height(NumberRoom), contentAlignment = Alignment.BottomCenter) {
        Txt(
            charge?.let { "${it.percent}" } ?: "–",
            Modifier.drawBehind {
                if (charge?.charging != true) return@drawBehind
                val w = 4.dp.toPx()
                val h = 7.dp.toPx()
                val at = Offset(size.width + 1.5.dp.toPx(), (size.height - h) / 2)
                val bolt = Path().apply {
                    moveTo(at.x + w * 0.65f, at.y)
                    lineTo(at.x, at.y + h * 0.58f)
                    lineTo(at.x + w, at.y + h * 0.42f)
                    lineTo(at.x + w * 0.35f, at.y + h)
                }
                drawPath(bolt, p.muted, style = Stroke(0.9.dp.toPx(), cap = StrokeCap.Round, join = StrokeJoin.Round))
            },
            size = 10.sp,
            weight = FontWeight.Medium,
            family = Grotesk,
            color = p.muted,
            lineHeight = 12.sp,
        )
    }
}

/** The part in the middle of its ring, [side] wide on a 24 unit grid: a solid shape, as lines would clog this small. */
private fun DrawScope.drawPart(part: Part, color: Color, side: Float) {
    val u = side / 24f
    val o = Offset(center.x - side / 2, center.y - side / 2)
    fun box(l: Float, t: Float, r: Float, b: Float) = Rect(o.x + l * u, o.y + t * u, o.x + r * u, o.y + b * u)
    fun rounded(rect: Rect, radius: Float) = Path().apply { addRoundRect(RoundRect(rect, CornerRadius(radius * u))) }
    fun bud() {
        // Leaning, as it sits in an ear: upright it would read as a letter.
        rotate(-16f) {
            val head = Path().apply { addOval(box(3.4f, 0f, 17f, 11.6f)) }
            drawPath(Path.combine(PathOperation.Union, head, rounded(box(11.8f, 3f, 16.8f, 24f), 2.5f)), color)
        }
    }
    when (part) {
        Part.LEFT -> bud()
        Part.RIGHT -> scale(-1f, 1f) { bud() }
        Part.CASE -> {
            // Cut where the lid opens, with the light under it.
            val cuts = Path().apply {
                addRect(box(0f, 8.6f, 24f, 9.9f))
                addOval(box(10.8f, 12.6f, 13.2f, 15f))
            }
            drawPath(Path.combine(PathOperation.Difference, rounded(box(1f, 3.6f, 23f, 20.6f), 7f), cuts), color)
        }
        Part.WHOLE -> {
            val band = box(4.4f, 3f, 19.6f, 18.2f)
            drawArc(color, 180f, 180f, false, band.topLeft, band.size, style = Stroke(2.2f * u))
            drawPath(rounded(box(2f, 11f, 7.6f, 21f), 2.6f), color)
            drawPath(rounded(box(16.4f, 11f, 22f, 21f), 2.6f), color)
        }
    }
}
