package io.github.junhcha.weaver.launcher.apps

import android.graphics.Color
import android.graphics.drawable.AdaptiveIconDrawable
import android.graphics.drawable.ColorDrawable
import android.graphics.drawable.InsetDrawable
import org.junit.Assert.assertEquals
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode

@RunWith(RobolectricTestRunner::class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@Config(sdk = [36])
class SquareIconTest {
    @Test
    fun `a layered icon fills the square and shows the middle two thirds of its layers`() {
        // The sign takes the middle half of its layer, so three quarters of what is shown.
        val icon = AdaptiveIconDrawable(ColorDrawable(Color.BLUE), InsetDrawable(ColorDrawable(Color.WHITE), 0.25f))
        val drawn = squareIcon(icon, 96)
        assertEquals(Color.BLUE, drawn.getPixel(0, 0))
        assertEquals(Color.BLUE, drawn.getPixel(95, 95))
        assertEquals(Color.BLUE, drawn.getPixel(10, 48))
        assertEquals(Color.WHITE, drawn.getPixel(14, 48))
        assertEquals(Color.WHITE, drawn.getPixel(81, 48))
        assertEquals(Color.BLUE, drawn.getPixel(85, 48))
    }

    @Test
    fun `an older icon stands whole on a light tile`() {
        val drawn = squareIcon(ColorDrawable(Color.RED), 100)
        assertEquals(Color.rgb(236, 236, 236), drawn.getPixel(5, 50))
        assertEquals(Color.RED, drawn.getPixel(10, 10))
        assertEquals(Color.RED, drawn.getPixel(89, 89))
        assertEquals(Color.rgb(236, 236, 236), drawn.getPixel(90, 50))
    }
}
