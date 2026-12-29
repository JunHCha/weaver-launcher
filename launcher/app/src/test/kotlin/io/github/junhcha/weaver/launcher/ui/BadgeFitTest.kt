package io.github.junhcha.weaver.launcher.ui

import org.junit.Assert.assertEquals
import org.junit.Test

class BadgeFitTest {
    private fun fit(room: Float, vararg counts: Int) = badgesThatFit(counts.toList(), room, digit = 7f)

    @Test
    fun `three stand by themselves and a fourth only as the last`() {
        assertEquals(0, fit(300f))
        assertEquals(3, fit(300f, 5, 4, 3))
        assertEquals(4, fit(300f, 5, 4, 3, 1))
        assertEquals(3, fit(300f, 5, 4, 3, 1, 1))
    }

    @Test
    fun `fewer stand where there is less room`() {
        // Each takes 24 for the icon, 7 a digit and 11 to the next; the count of the others takes 11 + 10 + 7.
        assertEquals(3, fit(143f, 5, 4, 3, 1, 1))
        assertEquals(2, fit(142f, 5, 4, 3, 1, 1))
        assertEquals(1, fit(100f, 5, 4, 3, 1, 1))
        assertEquals(0, fit(20f, 5, 4, 3, 1, 1))
        // Past 99 the number stops growing.
        assertEquals(1, fit(45f, 1000))
        assertEquals(0, fit(44f, 1000))
    }
}
