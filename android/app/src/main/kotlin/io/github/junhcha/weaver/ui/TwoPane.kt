package io.github.junhcha.weaver.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.width
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp

/** Two columns only when the list and minimum document fit, independent of orientation. */
@Suppress("UNUSED_PARAMETER")
fun isWide(maxWidth: Dp, maxHeight: Dp): Boolean = maxWidth >= WeaverTokens.number("layout.expandMin").dp &&
    maxWidth >= (WeaverTokens.number("layout.listMin") + WeaverTokens.number("layout.docMin")).dp

internal fun listPaneWidth(width: Dp): Dp = (width * 0.38f)
    .coerceIn(WeaverTokens.number("layout.listMin").dp, WeaverTokens.number("layout.listMax").dp)

/**
 * Wide: list (42%) | divider | detail (58%), with [emptyDetail] while nothing is selected.
 * Narrow: the detail fills the screen while selected, the list otherwise. [wide] lets a parent that already measured
 * the same bounds decide, so both always agree.
 */
@Composable
fun TwoPane(list: @Composable () -> Unit, detail: (@Composable () -> Unit)?, emptyDetail: String, wide: Boolean? = null) {
    BoxWithConstraints(Modifier.fillMaxSize()) {
        val paneWidth = listPaneWidth(maxWidth)
        if (wide ?: isWide(maxWidth, maxHeight)) {
            Row(Modifier.fillMaxSize()) {
                Box(Modifier.width(paneWidth).fillMaxHeight().drawBehind { drawLine(WeaverTokens.line, Offset(size.width, 0f), Offset(size.width, size.height), 1.dp.toPx()) }) { list() }
                Box(Modifier.weight(1f).fillMaxHeight().testTag("two-pane-detail")) {
                    if (detail != null) detail()
                    else Box(Modifier.fillMaxSize(), contentAlignment = Alignment.Center) { Muted(emptyDetail) }
                }
            }
        } else if (detail != null) detail() else list()
    }
}
