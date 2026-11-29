/** Approval panel remains visually stable at folded and expanded widths. */
package io.github.junhcha.weaver.ui

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import androidx.activity.compose.setContent
import androidx.compose.material3.Surface
import androidx.compose.ui.test.junit4.v2.createAndroidComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import java.io.File
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import kotlin.math.abs
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode

@RunWith(RobolectricTestRunner::class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@Config(sdk = [36])
class ApprovalGoldenTest {
    @get:Rule val compose = createAndroidComposeRule<androidx.activity.ComponentActivity>()

    @Test @Config(qualifiers = "w412dp-h1224dp-mdpi")
    fun folded() = compare("folded") { ApprovalMockupGolden(expanded = false) }

    @Test @Config(qualifiers = "w412dp-h760dp-mdpi")
    fun review() = compare("review") { ApprovalReviewGolden() }

    @Test @Config(qualifiers = "w412dp-h900dp-mdpi")
    fun risky() = compare("risky") { ApprovalRiskPreview() }

    @Test @Config(qualifiers = "w900dp-h1245dp-mdpi")
    fun expanded() = compare("expanded") { ApprovalMockupGolden(expanded = true) }

    private fun compare(name: String, content: @androidx.compose.runtime.Composable () -> Unit) {
        compose.activity.setContent { Surface { content() } }
        compose.waitForIdle()
        if (name == "review") { compose.onNodeWithText("맞음").performClick(); compose.waitForIdle() }
        val view = compose.activity.window.decorView
        val actual = Bitmap.createBitmap(view.width, view.height, Bitmap.Config.ARGB_8888)
        view.draw(android.graphics.Canvas(actual))
        val dir = File(System.getProperty("weaver.designDir")).parentFile.resolve("android/app/src/test/resources/approval-goldens")
        val file = dir.resolve("$name.png")
        if (System.getenv("WEAVER_WRITE_APPROVAL_GOLDENS") == "1") {
            dir.mkdirs()
            file.outputStream().use { actual.compress(Bitmap.CompressFormat.PNG, 100, it) }
            return
        }
        val expected = requireNotNull(BitmapFactory.decodeFile(file.path)) { "Missing golden: $file" }
        assertEquals("width", expected.width, actual.width)
        assertEquals("height", expected.height, actual.height)
        val expectedPixels = IntArray(expected.width * expected.height)
        val actualPixels = IntArray(actual.width * actual.height)
        expected.getPixels(expectedPixels, 0, expected.width, 0, 0, expected.width, expected.height)
        actual.getPixels(actualPixels, 0, actual.width, 0, 0, actual.width, actual.height)
        // Allow small antialiasing differences across font renderers: a pixel differs only if
        // any channel differs by more than 8/255, and at most 1% of pixels may differ.
        val changed = expectedPixels.indices.count { i ->
            listOf(0, 8, 16, 24).any { shift ->
                abs(((expectedPixels[i] ushr shift) and 255) - ((actualPixels[i] ushr shift) and 255)) > 8
            }
        }
        assertTrue("changed pixels: $changed / ${expectedPixels.size} (limit 1%)", changed.toLong() * 100 <= expectedPixels.size.toLong())
    }
}
