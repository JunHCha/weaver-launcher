package io.github.junhcha.weaver.launcher.ui

import org.junit.Assert.assertEquals
import org.junit.Test

class NoticeFitTest {
    private fun fit(room: Float, vararg counts: Int) = iconsThatFit(counts.toList(), room, digit = 7f)

    @Test
    fun `all stand where there is room, and fewer where there is less`() {
        // Each takes 24 for the icon, 7 a digit and 11 to the next; the count of the others takes 11 + 14.
        assertEquals(0, fit(300f))
        assertEquals(5, fit(199f, 5, 4, 3, 1, 1))
        assertEquals(4, fit(198f, 5, 4, 3, 1, 1))
        assertEquals(4, fit(182f, 5, 4, 3, 1, 1))
        assertEquals(3, fit(181f, 5, 4, 3, 1, 1))
        assertEquals(1, fit(60f, 5, 4, 3, 1, 1))
        assertEquals(0, fit(20f, 5, 4, 3, 1, 1))
    }

    @Test
    fun `past 99 the number stops growing`() {
        assertEquals(1, fit(45f, 1000))
        assertEquals(0, fit(44f, 1000))
    }
}
