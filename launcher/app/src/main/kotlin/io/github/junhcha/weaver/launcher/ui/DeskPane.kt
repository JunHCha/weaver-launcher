package io.github.junhcha.weaver.launcher.ui

import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.tween
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.wrapContentHeight
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.BiasAlignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import io.github.junhcha.weaver.launcher.LauncherViewModel
import io.github.junhcha.weaver.launcher.dock.SWITCH_COUNT
import io.github.junhcha.weaver.launcher.dock.SwitchPos

private val Side = 22.dp
private val BarHeight = 62.dp

/** Kept off the bottom edge, where the system takes upward swipes. */
private val BarBottom = 30.dp

/** Where a large clock stands in the room above the switches: a little higher than the middle. */
val ClockHeight = BiasAlignment.Vertical(-0.18f)

/** What is left of a large clock while the names on a switch are shown over it. */
const val TipDim = 0.12f

/** Right of the month when the folded phone lies on its side: only a large clock and the switches. */
@Composable
fun DeskPane(vm: LauncherViewModel, leftRoom: Dp, modifier: Modifier = Modifier) {
    var hold by remember { mutableStateOf<SwitchHold?>(null) }
    BoxWithConstraints(modifier) {
        val paneW = maxWidth
        val clear by animateFloatAsState(if (hold == null) 1f else TipDim, tween(120), label = "clock")
        Column(
            Modifier
                .padding(start = Side, end = Side, bottom = BarBottom + BarHeight)
                .fillMaxHeight()
                .wrapContentHeight(ClockHeight)
                .graphicsLayer { alpha = clear },
        ) {
            ClockFace(clockScale(paneW - Side * 2, fill = false))
            Box(Modifier.padding(top = 6.dp)) { DateLine(16.sp) }
            PodsBelow(vm, 54.dp, Modifier.padding(top = 22.dp))
        }
        SwitchBar(
            hold = hold,
            onHold = { hold = it },
            onRelease = { switch, pos ->
                hold = null
                if (pos != null) vm.throwSwitch(switch, pos)
            },
            modifier = Modifier
                .align(Alignment.BottomStart)
                .padding(start = Side, end = Side, bottom = BarBottom)
                .fillMaxWidth()
                .height(BarHeight),
        )
        hold?.let { h ->
            Box(Modifier.align(Alignment.BottomStart)) {
                SwitchTooltip(
                    names = SwitchPos.entries.map { vm.appOn(h.switch, it)?.label ?: "Empty" },
                    active = h.pos.ordinal,
                    centerX = Side + (paneW - Side * 2) / SWITCH_COUNT * (h.switch + 0.5f),
                    leftRoom = leftRoom,
                    bottom = BarBottom + BarHeight + 10.dp,
                )
            }
        }
    }
}
