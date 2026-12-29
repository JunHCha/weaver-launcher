package io.github.junhcha.weaver.launcher.ui

import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import io.github.junhcha.weaver.launcher.LauncherViewModel
import io.github.junhcha.weaver.launcher.pods.PodCharge
import io.github.junhcha.weaver.launcher.pods.PodsRepository
import io.github.junhcha.weaver.launcher.theme.Grotesk
import io.github.junhcha.weaver.launcher.theme.LocalPalette

/** Room the line takes above the list while it is there. */
val PodsLineHeight = 24.dp

/** The AirPods battery, small, between the date and the list. Until access was asked for once, an offer to turn it on. */
@Composable
fun PodsLine(vm: LauncherViewModel, modifier: Modifier = Modifier) {
    val p = LocalPalette.current
    val permission = rememberLauncherForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) {
        vm.onPodsPermission()
    }
    val pods = vm.pods
    if (pods != null) {
        val drawn = rememberTimeline(Unit, 0.9f)
        val parts = listOf(
            Triple("L", "Left", pods.left),
            Triple("R", "Right", pods.right),
            Triple("Case", "Case", pods.case),
            Triple("AirPods", "AirPods", pods.whole),
        ).filter { it.third != null }
        Row(
            modifier.height(PodsLineHeight).clearAndSetSemantics {
                contentDescription = "AirPods battery. " + parts.joinToString { (_, name, charge) ->
                    "$name ${charge!!.percent}%" + if (charge.charging) " charging" else ""
                }
            },
            horizontalArrangement = Arrangement.spacedBy(12.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            parts.forEachIndexed { i, (label, _, charge) ->
                Gauge(label, charge!!) { span(drawn.value, i * 0.12f, 0.6f) }
            }
        }
    } else if (vm.offerPods) {
        Row(
            modifier.height(PodsLineHeight).tap { permission.launch(PodsRepository.PERMISSIONS) },
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Txt(
                "Show AirPods battery",
                Modifier.drawBehind {
                    drawLine(p.accent, Offset(0f, size.height), Offset(size.width, size.height), 1.dp.toPx())
                },
                size = 13.sp,
                weight = FontWeight.Medium,
            )
        }
    }
}

/** A label, a hairline with the charge drawn over it in a heavier stroke, and the number. Orange only when it runs low. */
@Composable
private fun Gauge(label: String, charge: PodCharge, drawn: () -> Float) {
    val p = LocalPalette.current
    Row(verticalAlignment = Alignment.CenterVertically) {
        Txt(label, size = 11.sp, weight = FontWeight.Medium, color = p.muted)
        Canvas(Modifier.padding(start = 5.dp, end = 5.dp).size(20.dp, 10.dp)) {
            val y = size.height / 2
            drawLine(p.ink, Offset(0f, y), Offset(size.width, y), Hair.toPx())
            val x = size.width * charge.percent / 100f * drawn()
            if (x > 0f) drawLine(if (charge.low) p.accent else p.ink, Offset(0f, y), Offset(x, y), 2.5.dp.toPx())
        }
        Txt("${charge.percent}%", size = 13.sp, weight = FontWeight.Medium, family = Grotesk)
        if (charge.charging) {
            Canvas(Modifier.padding(start = 3.dp).size(7.dp, 11.dp)) {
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
