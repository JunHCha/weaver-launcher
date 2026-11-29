/** Captures the synthetic now screen for visual comparison with the approved design. */
package io.github.junhcha.weaver.ui

import android.graphics.Bitmap
import androidx.activity.compose.setContent
import androidx.compose.material3.Surface
import androidx.compose.ui.test.junit4.v2.createAndroidComposeRule
import java.io.File
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode

@RunWith(RobolectricTestRunner::class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@Config(sdk = [36])
class NowCaptureTest {
    @get:Rule val compose = createAndroidComposeRule<androidx.activity.ComponentActivity>()

    @Test @Config(qualifiers = "w412dp-h1224dp-mdpi")
    fun folded() = capture("folded", false)

    @Test @Config(qualifiers = "w900dp-h1245dp-mdpi")
    fun expanded() = capture("expanded", true)

    private fun capture(name: String, expanded: Boolean) {
        // A capture tool, not a test: it asserts nothing and runs only when WEAVER_NOW_CAPTURE_DIR is set.
        org.junit.Assume.assumeTrue(System.getenv("WEAVER_NOW_CAPTURE_DIR") != null)
        compose.activity.setContent { Surface { ApprovalMockupGolden(expanded) } }
        compose.waitForIdle()
        val view = compose.activity.window.decorView
        val actual = Bitmap.createBitmap(view.width, view.height, Bitmap.Config.ARGB_8888)
        view.draw(android.graphics.Canvas(actual))
        File(System.getenv("WEAVER_NOW_CAPTURE_DIR"), "weaver-now-$name.png").outputStream().use {
            actual.compress(Bitmap.CompressFormat.PNG, 100, it)
        }
    }
}
