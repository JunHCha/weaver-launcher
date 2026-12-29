package io.github.junhcha.weaver.launcher.ui

import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp

/** How the home screen is arranged. It follows from the room there is, so turning or folding the phone picks it. */
enum class HomeLayout {
    /** Folded, upright: the app list alone. */
    COVER,

    /** Folded, lying on its side: the month, a large clock and the switches. Something to stand on a desk. */
    DESK,

    /** Unfolded, wide: the month on the left, the apps on the right. */
    SIDE,

    /** Unfolded, tall: the month above, the apps below. */
    STACKED;

    companion object {
        fun of(width: Dp, height: Dp): HomeLayout = when {
            width > height && height < 520.dp -> DESK
            width < 600.dp -> COVER
            height > width -> STACKED
            else -> SIDE
        }
    }
}
