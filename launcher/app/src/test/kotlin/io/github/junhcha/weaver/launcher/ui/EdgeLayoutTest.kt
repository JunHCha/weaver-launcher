package io.github.junhcha.weaver.launcher.ui

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class EdgeLayoutTest {
    private fun layout(count: Int) = EdgeLayout(count, 420f, pitchMax = 30f, readable = 20f, lens = 24f)

    @Test
    fun `a short alphabet shows every letter, centered, and does not move under the finger`() {
        val e = layout(10)
        assertEquals(1, e.step)
        assertEquals(75f, e.restY(0), 0.01f)
        assertTrue((0..9).all { e.rests(it, active = 4) })
        for (i in 0..9) {
            assertEquals(e.restY(i), e.held(i, 4.5f).y, 0.01f)
            assertEquals(1f, e.held(i, 4.5f).alpha, 0f)
        }
    }

    @Test
    fun `a long alphabet leaves letters out at rest and nothing touches the current one`() {
        val e = layout(40)
        assertEquals(2, e.step)
        for (active in 0 until 40) {
            val drawn = (0 until 40).filter { e.rests(it, active) }
            assertTrue(active in drawn)
            assertTrue(drawn.zipWithNext().all { (a, b) -> e.restY(b) - e.restY(a) >= 20f })
        }
    }

    @Test
    fun `the letters around the finger open up, stay in the column and never run into the rest`() {
        for (count in listOf(22, 30, 40)) {
            val e = layout(count)
            var scrub = 0f
            while (scrub < count) {
                val seen = (0 until count).map { e.held(it, scrub) }.filter { it.alpha > 0.2f }
                assertTrue(seen.all { it.y in 0f..420f })
                assertTrue("$count at $scrub", seen.zipWithNext().all { (a, b) -> b.y - a.y >= 19.9f })
                assertEquals(1f, e.held(scrub.toInt(), scrub).alpha, 0f)
                scrub += 0.1f
            }
        }
    }

    @Test
    fun `a touch anywhere on the column finds a letter, also one that is not drawn`() {
        val e = layout(40)
        assertEquals(0, e.at(-50f).toInt())
        assertEquals(39, e.at(900f).toInt())
        assertEquals(21, e.at(e.restY(21)).toInt())
        assertFalse(e.rests(21, active = 0))
    }
}
