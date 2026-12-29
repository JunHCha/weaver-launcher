package io.github.junhcha.weaver.launcher.ui

import kotlin.math.abs
import kotlin.math.ceil
import kotlin.math.exp

/** Where a letter is drawn: [y] is its middle, measured down the column, and [grow] runs from 0 to 1 under the finger. */
data class EdgeSpot(val y: Float, val alpha: Float, val grow: Float)

/**
 * Places [count] letters down a column of [height]. The column is only as tall as the app list, so a long
 * alphabet does not fit at a readable size: at rest every [step]th letter is drawn, and around a held
 * finger the letters in between open up at [lens] apart. All lengths are in one unit, whichever it is.
 */
class EdgeLayout(val count: Int, val height: Float, pitchMax: Float, readable: Float, lens: Float) {
    /** Height that belongs to one letter for touch, drawn or not. */
    val pitch: Float = if (count == 0) pitchMax else (height / count).coerceAtMost(pitchMax)
    private val top = (height - pitch * count) / 2

    /** Every how many letters one is drawn at rest. */
    val step: Int = if (pitch <= 0f) 1 else ceil(readable / pitch - 0.001f).toInt().coerceAtLeast(1)
    private val open = if (step > 1) maxOf(lens, pitch) else pitch

    /** The place along the alphabet, 0 to [count], that belongs to a touch at [y]. */
    fun at(y: Float): Float = ((y - top) / pitch).coerceIn(0f, count - 0.001f)

    fun restY(i: Int): Float = top + pitch * (i + 0.5f)

    /** Middle of the opened letters: under the finger, but far enough from both ends for them to stay in the column. */
    fun center(scrub: Float): Float {
        val y = top + pitch * scrub
        val above = open * minOf(scrub, REACH)
        val below = open * minOf(count - scrub, REACH)
        return if (above + below > height) y else y.coerceIn(above, height - below)
    }

    /** The current letter [active] is always drawn, and the ones it would touch give way to it. */
    fun rests(i: Int, active: Int): Boolean = i == active || (i % step == 0 && abs(i - active) >= step)

    fun held(i: Int, scrub: Float): EdgeSpot {
        val d = i + 0.5f - scrub
        val grow = exp(-(d * d) / 5f)
        if (step == 1) return EdgeSpot(restY(i), 1f, grow)
        val mid = center(scrub)
        if (abs(d) <= REACH) return EdgeSpot(mid + d * open, (REACH - abs(d)).coerceIn(0f, 1f), grow)
        // Letters further off stay where they were, once they are clear of the opened ones.
        val clear = (abs(restY(i) - mid) - (REACH + 0.5f) * open) / open
        return EdgeSpot(restY(i), if (i % step == 0) clear.coerceIn(0f, 1f) else 0f, 0f)
    }

    private companion object {
        /** Letters opened up on each side of the finger. */
        const val REACH = 3.5f
    }
}
