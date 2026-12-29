package io.github.junhcha.weaver.launcher.ui

import android.view.HapticFeedbackConstants
import androidx.compose.animation.animateColorAsState
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.tween
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.draw.shadow
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.TransformOrigin
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.layout
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.Constraints
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import io.github.junhcha.weaver.launcher.LauncherViewModel
import io.github.junhcha.weaver.launcher.dock.SWITCH_COUNT
import io.github.junhcha.weaver.launcher.dock.SwitchPos
import io.github.junhcha.weaver.launcher.dock.switchPosition
import io.github.junhcha.weaver.launcher.theme.Grotesk
import io.github.junhcha.weaver.launcher.theme.LocalPalette
import kotlin.math.abs

/** Which switch is held and how it is thrown. */
data class SwitchHold(val switch: Int, val pos: SwitchPos)

private val BarShape = RoundedCornerShape(12.dp)

/**
 * Five rocker switches joined into one plain bar. Nothing is printed on it: a held switch shows
 * only as shading that follows the side being pressed. Touching reports [onHold]; lifting reports
 * [onRelease] with the final position, or null when the finger slid away sideways.
 */
@Composable
fun SwitchBar(
    hold: SwitchHold?,
    onHold: (SwitchHold) -> Unit,
    onRelease: (switch: Int, pos: SwitchPos?) -> Unit,
    modifier: Modifier = Modifier,
) {
    val p = LocalPalette.current
    val view = LocalView.current
    val currentOnHold by rememberUpdatedState(onHold)
    val currentOnRelease by rememberUpdatedState(onRelease)
    val shade = List(SWITCH_COUNT * 3) { i ->
        val on = hold != null && hold.switch == i / 3 && hold.pos.ordinal == i % 3
        animateFloatAsState(if (on) 1f else 0f, tween(80), label = "shade")
    }
    val dark = p.dark
    val black = Color.Black
    val white = Color.White
    val deep = black.copy(alpha = if (dark) 0.6f else 0.22f)

    Box(
        modifier
            .semantics { contentDescription = "App switches. Touch to see the app, slide up or down for the others." }
            .shadow(3.dp, BarShape)
            .border(Hair, if (dark) white.copy(alpha = 0.18f) else p.ink.copy(alpha = 0.32f), BarShape)
            .clip(BarShape)
            .drawBehind {
                val w = size.width
                val h = size.height
                val key = w / SWITCH_COUNT
                val px = 1.dp.toPx()
                // The shadow the bar's edge throws on a side that is pressed in.
                val lip = h * 0.16f
                drawRect(Brush.verticalGradient(listOf(p.capTop, p.capBottom)))
                drawRect(white.copy(alpha = if (dark) 0.16f else 0.95f), size = Size(w, px))
                drawRect(black.copy(alpha = if (dark) 0.4f else 0.1f), topLeft = Offset(0f, h - px), size = Size(w, px))

                for (i in 0 until SWITCH_COUNT) {
                    val left = Offset(key * i, 0f)
                    val cell = Size(key, h)
                    val up = shade[i * 3 + SwitchPos.UP.ordinal].value
                    val mid = shade[i * 3 + SwitchPos.TAP.ordinal].value
                    val down = shade[i * 3 + SwitchPos.DOWN.ordinal].value
                    if (up > 0f) {
                        // Upper half pressed in: dark and recessed above, catching light below.
                        drawRect(
                            Brush.verticalGradient(
                                0f to black.copy(alpha = if (dark) 0.42f else 0.2f),
                                0.52f to black.copy(alpha = if (dark) 0.12f else 0.05f),
                                0.52f to white.copy(alpha = if (dark) 0.03f else 0.25f),
                                1f to white.copy(alpha = if (dark) 0.14f else 0.7f),
                            ),
                            left, cell, alpha = up,
                        )
                        drawRect(Brush.verticalGradient(listOf(deep, Color.Transparent), 0f, lip), left, Size(key, lip), alpha = up)
                    }
                    if (down > 0f) {
                        drawRect(
                            Brush.verticalGradient(
                                0f to white.copy(alpha = if (dark) 0.14f else 0.7f),
                                0.48f to white.copy(alpha = if (dark) 0.03f else 0.25f),
                                0.48f to black.copy(alpha = if (dark) 0.12f else 0.05f),
                                1f to black.copy(alpha = if (dark) 0.42f else 0.2f),
                            ),
                            left, cell, alpha = down,
                        )
                        drawRect(
                            Brush.verticalGradient(listOf(Color.Transparent, deep), h - lip, h),
                            Offset(left.x, h - lip), Size(key, lip), alpha = down,
                        )
                    }
                    if (mid > 0f) {
                        drawRect(black.copy(alpha = if (dark) 0.22f else 0.09f), left, cell, alpha = mid)
                        drawRect(Brush.verticalGradient(listOf(deep, Color.Transparent), 0f, lip * 0.7f), left, Size(key, lip * 0.7f), alpha = mid * 0.7f)
                    }
                    if (i > 0) {
                        // A crease between neighbours: one dark line and its lit edge.
                        drawRect(if (dark) black.copy(alpha = 0.35f) else p.ink.copy(alpha = 0.13f), left, Size(px, h))
                        drawRect(white.copy(alpha = if (dark) 0.07f else 0.65f), Offset(left.x + px, 0f), Size(px, h))
                    }
                }
            }
            .pointerInput(Unit) {
                val slop = 14.dp.toPx()
                val cancel = 44.dp.toPx()
                awaitEachGesture {
                    val down = awaitFirstDown()
                    down.consume()
                    val switch = (down.position.x / (size.width / SWITCH_COUNT.toFloat())).toInt().coerceIn(0, SWITCH_COUNT - 1)
                    var pos: SwitchPos? = SwitchPos.TAP
                    var lifted = false
                    view.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP)
                    currentOnHold(SwitchHold(switch, SwitchPos.TAP))
                    try {
                        while (!lifted) {
                            val change = awaitPointerEvent().changes.firstOrNull { it.id == down.id }
                            if (change == null) {
                                pos = null
                                break
                            }
                            change.consume()
                            if (!change.pressed) {
                                lifted = true
                            } else if (pos != null) {
                                val d = change.position - down.position
                                val next = switchPosition(d.x, d.y, slop, cancel)
                                if (next != pos) {
                                    pos = next
                                    if (next != null) {
                                        view.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
                                        currentOnHold(SwitchHold(switch, next))
                                    } else {
                                        currentOnRelease(switch, null)
                                    }
                                }
                            }
                        }
                    } finally {
                        // Also runs when the system takes the gesture away, so no switch stays held.
                        if (pos != null) currentOnRelease(switch, if (lifted) pos else null)
                    }
                }
            },
    )
}

/**
 * The three apps of the held switch, stacked above it. The one that would open is filled with ink
 * and steps out along a curve, the way the edge letters do. No orange here.
 *
 * Place it in a box aligned to the bottom start of the pane. [centerX] is the middle of the held
 * switch and [leftRoom] the free space left of the pane.
 */
@Composable
fun SwitchTooltip(names: List<String>, active: Int, centerX: Dp, leftRoom: Dp, bottom: Dp) {
    val p = LocalPalette.current
    val alignLeft = leftRoom + centerX + 20.dp - 176.dp < 8.dp
    Column(
        modifier = Modifier.layout { measurable, _ ->
            val placeable = measurable.measure(Constraints())
            val anchor = if (alignLeft) (centerX - 20.dp).roundToPx() else (centerX + 20.dp).roundToPx() - placeable.width
            layout(0, 0) { placeable.place(anchor, -placeable.height - bottom.roundToPx()) }
        },
        horizontalAlignment = if (alignLeft) Alignment.Start else Alignment.End,
        verticalArrangement = Arrangement.spacedBy(3.dp),
    ) {
        names.forEachIndexed { k, name ->
            val distance = abs(k - active)
            val on = distance == 0
            val shift by animateFloatAsState(if (on) 20f else if (distance == 1) 6f else 0f, tween(120), label = "tipShift")
            val scale by animateFloatAsState(if (on) 1f else if (distance == 1) 0.8f else 0.72f, tween(120), label = "tipScale")
            val fill by animateColorAsState(if (on) p.ink else p.paper, tween(120), label = "tipFill")
            val text by animateColorAsState(if (on) p.paper else p.muted, tween(120), label = "tipText")
            val shape = RoundedCornerShape(16.dp)
            Box(
                Modifier
                    .graphicsLayer {
                        translationX = (if (alignLeft) 1 else -1) * shift.dp.toPx()
                        scaleX = scale
                        scaleY = scale
                        transformOrigin = TransformOrigin(if (alignLeft) 0f else 1f, 0.5f)
                    }
                    .then(if (on) Modifier.shadow(6.dp, shape) else Modifier.border(Hair, p.gridLine, shape))
                    .background(fill, shape)
                    .height(32.dp)
                    .padding(horizontal = 14.dp),
                contentAlignment = Alignment.Center,
            ) {
                Txt(name, size = 15.sp, weight = if (on) FontWeight.Bold else FontWeight.Medium, color = text, family = Grotesk)
            }
        }
    }
}

/** A grid of the fifteen places an app can sit: five switches across, slide up / tap / slide down. */
@Composable
fun AssignPanel(vm: LauncherViewModel, modifier: Modifier = Modifier) {
    val app = vm.assigning ?: return
    val p = LocalPalette.current
    Column(
        modifier
            .shadow(14.dp, BarShape)
            .background(p.paper, BarShape)
            .border(Hair, p.ink, BarShape)
            .clip(BarShape)
            .pointerInput(Unit) {},
    ) {
        Row(Modifier.height(40.dp).padding(start = 14.dp), verticalAlignment = Alignment.CenterVertically) {
            Txt("Put ${app.label} on a switch", Modifier.weight(1f), size = 13.sp, weight = FontWeight.Medium)
            Box(Modifier.width(44.dp).height(40.dp).tap { vm.assigning = null }, contentAlignment = Alignment.Center) {
                Icon(Glyph.CLOSE, Modifier.semantics { contentDescription = "Close" }, size = 16.dp)
            }
        }
        for (pos in SwitchPos.entries) {
            Row(Modifier.fillMaxWidth()) {
                for (switch in 0 until SWITCH_COUNT) {
                    val current = vm.appOn(switch, pos)
                    val mine = current?.key == app.key
                    val how = when (pos) {
                        SwitchPos.UP -> "slide up"
                        SwitchPos.TAP -> "tap"
                        SwitchPos.DOWN -> "slide down"
                    }
                    Box(
                        Modifier
                            .weight(1f)
                            .height(40.dp)
                            .drawBehind {
                                val line = Hair.toPx()
                                drawRect(p.gridLine, size = Size(size.width, line))
                                if (switch > 0) drawRect(p.gridLine, size = Size(line, size.height))
                            }
                            .semantics { contentDescription = "Switch ${switch + 1}, $how. Now ${current?.label ?: "empty"}" }
                            .tap { vm.assign(switch, pos) }
                            .padding(horizontal = 4.dp),
                        contentAlignment = Alignment.Center,
                    ) {
                        BasicCellText(
                            text = current?.label ?: "·",
                            strong = pos == SwitchPos.TAP || mine,
                            color = if (pos == SwitchPos.TAP || mine) p.ink else p.muted,
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun BasicCellText(text: String, strong: Boolean, color: Color) {
    androidx.compose.foundation.text.BasicText(
        text = text,
        style = androidx.compose.ui.text.TextStyle(
            color = color,
            fontSize = 10.sp,
            fontWeight = if (strong) FontWeight.Bold else FontWeight.Medium,
            fontFamily = io.github.junhcha.weaver.launcher.theme.Inter,
            textAlign = TextAlign.Center,
        ),
        maxLines = 1,
        overflow = androidx.compose.ui.text.style.TextOverflow.Ellipsis,
    )
}
