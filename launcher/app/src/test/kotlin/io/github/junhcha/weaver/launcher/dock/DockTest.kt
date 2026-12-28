package io.github.junhcha.weaver.launcher.dock

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class DockTest {
    @Test
    fun `an app sits on one slot and moves when assigned again`() {
        val dock = Dock().assign("phone", 0, SwitchPos.TAP).assign("phone", 3, SwitchPos.UP)
        assertNull(dock[0, SwitchPos.TAP])
        assertEquals("phone", dock[3, SwitchPos.UP])
        assertEquals(setOf("phone"), dock.pinned)
    }

    @Test
    fun `assigning replaces what was on the slot`() {
        val dock = Dock().assign("a", 2, SwitchPos.DOWN).assign("b", 2, SwitchPos.DOWN)
        assertEquals("b", dock[2, SwitchPos.DOWN])
        assertEquals(setOf("b"), dock.pinned)
    }

    @Test
    fun `picking the slot an app is already on takes it off`() {
        val dock = Dock().assign("a", 1, SwitchPos.TAP).assign("a", 1, SwitchPos.TAP)
        assertEquals(emptySet<String>(), dock.pinned)
    }

    @Test
    fun `stored form survives a round trip and bad input gives an empty dock`() {
        val dock = Dock().assign("pkg/Main#0", 0, SwitchPos.UP).assign("other/X#10", 4, SwitchPos.DOWN)
        assertEquals(dock, Dock.decode(dock.encode()))
        assertEquals(Dock(), Dock.decode(null))
        assertEquals(Dock(), Dock.decode("only\ntwo"))
    }

    @Test
    fun `a switch is thrown past the slop and let go when the finger leaves sideways`() {
        assertEquals(SwitchPos.TAP, switchPosition(0f, 0f, 14f, 44f))
        assertEquals(SwitchPos.TAP, switchPosition(10f, -14f, 14f, 44f))
        assertEquals(SwitchPos.UP, switchPosition(0f, -15f, 14f, 44f))
        assertEquals(SwitchPos.DOWN, switchPosition(-30f, 20f, 14f, 44f))
        assertNull(switchPosition(45f, -20f, 14f, 44f))
        assertNull(switchPosition(-45f, 0f, 14f, 44f))
    }
}
