package io.github.junhcha.weaver.launcher.ui

import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import io.github.junhcha.weaver.launcher.LauncherViewModel
import io.github.junhcha.weaver.launcher.dock.SWITCH_COUNT
import io.github.junhcha.weaver.launcher.dock.SwitchPos

private val Side = 22.dp
private val BarHeight = 56.dp

/** Kept off the bottom edge, where the system takes upward swipes. */
private val BarBottom = 30.dp

/** Right of the month when the folded phone lies on its side: only a large clock and the switches. */
@Composable
fun DeskPane(vm: LauncherViewModel, leftRoom: Dp, modifier: Modifier = Modifier) {
    var hold by remember { mutableStateOf<SwitchHold?>(null) }
    BoxWithConstraints(modifier) {
        val paneW = maxWidth
        DeskClock(Modifier.padding(start = Side, end = Side, top = 18.dp).fillMaxWidth())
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
