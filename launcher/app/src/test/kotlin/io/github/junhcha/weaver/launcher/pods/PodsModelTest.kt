package io.github.junhcha.weaver.launcher.pods

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class PodsModelTest {
    /** A status with the given model, state, bud levels and flags/case byte; the rest is not read. */
    private fun status(state: Int, buds: Int, flagsAndCase: Int, model: Int = 0x1420, prefix: Int = 1): ByteArray =
        intArrayOf(0x07, 0x19, prefix, model shr 8, model and 0xFF, state, buds, flagsAndCase)
            .map { it.toByte() }.toByteArray().copyOf(PODS_MESSAGE_SIZE)

    @Test
    fun `left bud talking puts itself in the low half`() {
        assertEquals(
            PodsBattery(left = PodCharge(80, true), right = PodCharge(90, false), case = PodCharge(60, true)),
            decodePods(status(state = 0x2B, buds = 0x98, flagsAndCase = 0x56)),
        )
    }

    @Test
    fun `right bud talking swaps the levels and the charging bits`() {
        assertEquals(
            PodsBattery(left = PodCharge(90, false), right = PodCharge(80, true), case = PodCharge(60, true)),
            decodePods(status(state = 0x0B, buds = 0x98, flagsAndCase = 0x56)),
        )
    }

    @Test
    fun `parts that do not report are left out`() {
        assertEquals(PodsBattery(right = PodCharge(100, false)), decodePods(status(state = 0x20, buds = 0xAF, flagsAndCase = 0x0F)))
        assertNull(decodePods(status(state = 0x20, buds = 0xFF, flagsAndCase = 0x0F)))
    }

    @Test
    fun `AirPods Max report one level`() {
        assertEquals(PodsBattery(whole = PodCharge(70, true)), decodePods(status(state = 0x20, buds = 0xF7, flagsAndCase = 0x1F, model = 0x0A20)))
    }

    @Test
    fun `other Apple broadcasts are ignored`() {
        val good = status(state = 0x20, buds = 0x98, flagsAndCase = 0x06)
        assertNull(decodePods(good.copyOf(12)))
        assertNull(decodePods(good.copyOf().also { it[0] = 0x10 }))
        assertNull(decodePods(status(state = 0x20, buds = 0x98, flagsAndCase = 0x06, prefix = 7)))
    }

    @Test
    fun `low means twenty percent or less and not charging`() {
        assertTrue(PodCharge(20, false).low)
        assertFalse(PodCharge(20, true).low)
        assertFalse(PodCharge(30, false).low)
    }

    @Test
    fun `a stranger farther away is ignored until the own pair has been quiet`() {
        val nearest = NearestPods()
        assertTrue(nearest.hear("mine", -50, 0, connected = true))
        assertFalse(nearest.hear("theirs", -60, 1_000, connected = true))
        // One weak broadcast from the own pair does not hand over to the stranger.
        assertTrue(nearest.hear("mine", -68, 2_000, connected = true))
        assertFalse(nearest.hear("theirs", -60, 3_000, connected = true))
        // The own pair changed its address, as it does every few minutes.
        assertTrue(nearest.hear("mine again", -49, 4_000, connected = true))
        assertTrue(nearest.hear("theirs", -60, 20_000, connected = true))
        assertFalse(nearest.hear("far away", -80, 40_000, connected = true))
    }

    @Test
    fun `a pair that is not connected to this phone has to be closer`() {
        assertTrue(NearestPods().hear("pair", -70, 0, connected = true))
        assertFalse(NearestPods().hear("pair", -70, 0, connected = false))
        assertTrue(NearestPods().hear("pair", -55, 0, connected = false))
    }
}
