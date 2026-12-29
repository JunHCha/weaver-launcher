package io.github.junhcha.weaver.launcher.dock

import kotlin.math.abs

/** Where a switch is thrown: slid up, tapped, or slid down. */
enum class SwitchPos { UP, TAP, DOWN }

const val SWITCH_COUNT = 5

/** Five switches, three apps each. Slot index = switch * 3 + position. A null slot is empty. */
data class Dock(val slots: List<String?> = List(SWITCH_COUNT * 3) { null }) {
    init {
        require(slots.size == SWITCH_COUNT * 3) { "dock needs ${SWITCH_COUNT * 3} slots" }
    }

    operator fun get(switch: Int, pos: SwitchPos): String? = slots[switch * 3 + pos.ordinal]

    val pinned: Set<String> get() = slots.filterNotNull().toSet()

    /**
     * Puts [appKey] on a slot. An app sits on one slot only, so it leaves its old one.
     * Picking the slot it is already on takes it off the switch.
     */
    fun assign(appKey: String, switch: Int, pos: SwitchPos): Dock {
        val target = switch * 3 + pos.ordinal
        val wasThere = slots[target] == appKey
        val next = slots.map { if (it == appKey) null else it }.toMutableList()
        if (!wasThere) next[target] = appKey
        return Dock(next)
    }

    fun encode(): String = slots.joinToString("\n") { it.orEmpty() }

    companion object {
        fun decode(text: String?): Dock {
            if (text == null) return Dock()
            val parts = text.split("\n")
            if (parts.size != SWITCH_COUNT * 3) return Dock()
            return Dock(parts.map { it.ifEmpty { null } })
        }
    }
}

/**
 * Reads a finger position relative to where it went down. Vertical travel past [slop] throws the
 * switch up or down. Sliding sideways past [cancel] lets go without opening anything (null).
 */
fun switchPosition(dx: Float, dy: Float, slop: Float, cancel: Float): SwitchPos? = when {
    abs(dx) > cancel -> null
    dy < -slop -> SwitchPos.UP
    dy > slop -> SwitchPos.DOWN
    else -> SwitchPos.TAP
}
