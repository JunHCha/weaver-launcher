/** Captures the synthetic now screen for visual comparison with the approved design. */
package io.github.junhcha.weaver.ui

import android.graphics.Bitmap
import androidx.activity.compose.setContent
import androidx.compose.material3.Surface
import androidx.compose.ui.test.junit4.v2.createAndroidComposeRule
import androidx.compose.foundation.layout.padding
import androidx.compose.ui.unit.dp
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

    @Test @Config(qualifiers = "w412dp-h900dp-mdpi")
    fun changes() = captureContent("changes") {
        val item = { n: Int -> io.github.junhcha.weaver.inbox.InboxDatabase.AlertItem("alt_" + n.toString().padStart(26, '0'), "wiki:page1", "wiki-overwrite",
            "원래 메시지", "2026-11-29T12:00:00Z", false, "s") }
        val page = io.github.junhcha.weaver.phone.WikiPage("page1", "샘플 연락 요약", io.github.junhcha.weaver.phone.TagKind.TOPIC, updated = java.time.LocalDate.of(2026, 11, 29), body = "")
        androidx.compose.foundation.layout.Column(androidx.compose.ui.Modifier.padding(16.dp), verticalArrangement = androidx.compose.foundation.layout.Arrangement.spacedBy(6.dp)) {
            ApprovalListContent(ApprovalPreviewFixtures.rows)
            ChangeAlertsContent(groupChangeAlerts((1..50).map(item)), listOf(page), emptyList(), {}, {}, {})
        }
    }

    private fun captureContent(name: String, content: @androidx.compose.runtime.Composable () -> Unit) {
        org.junit.Assume.assumeTrue(System.getenv("WEAVER_NOW_CAPTURE_DIR") != null)
        compose.activity.setContent { WeaverTheme { Surface(color = WeaverTokens.bg) { content() } } }
        compose.waitForIdle()
        val view = compose.activity.window.decorView
        val actual = Bitmap.createBitmap(view.width, view.height, Bitmap.Config.ARGB_8888)
        view.draw(android.graphics.Canvas(actual))
        File(System.getenv("WEAVER_NOW_CAPTURE_DIR"), "weaver-now-$name.png").outputStream().use { actual.compress(Bitmap.CompressFormat.PNG, 100, it) }
    }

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
