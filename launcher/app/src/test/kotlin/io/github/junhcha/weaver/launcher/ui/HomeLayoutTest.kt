package io.github.junhcha.weaver.launcher.ui

import androidx.compose.ui.unit.dp
import org.junit.Assert.assertEquals
import org.junit.Test

class HomeLayoutTest {
    @Test
    fun `fold and turn decide the layout, with and without system bars`() {
        assertEquals(HomeLayout.COVER, HomeLayout.of(416.dp, 656.dp))
        assertEquals(HomeLayout.DESK, HomeLayout.of(656.dp, 416.dp))
        assertEquals(HomeLayout.DESK, HomeLayout.of(590.dp, 360.dp))
        assertEquals(HomeLayout.SIDE, HomeLayout.of(868.dp, 600.dp))
        assertEquals(HomeLayout.STACKED, HomeLayout.of(656.dp, 868.dp))
        assertEquals(HomeLayout.STACKED, HomeLayout.of(656.dp, 800.dp))
    }
}
