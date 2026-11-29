/** The debug setting persists the approval panel choice and the now screen uses it. */
package io.github.junhcha.weaver.ui

import android.content.Context
import androidx.compose.material3.Text
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.test.core.app.ApplicationProvider
import java.time.ZoneId
import org.junit.After
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class ApprovalRendererTest {
    @get:Rule val compose = createComposeRule()
    private val context = ApplicationProvider.getApplicationContext<Context>()

    @Before fun reset() { context.getSharedPreferences("approval-renderer", Context.MODE_PRIVATE).edit().clear().commit() }
    @After fun cleanup() = reset()

    @Test fun setting_changes_the_panel_when_returning_to_now() {
        var settings by mutableStateOf(false)
        compose.setContent {
            WeaverTheme {
                if (settings) ApprovalRendererSetting()
                else ApprovalRenderer({}, emptyMap(), ZoneId.of("Asia/Seoul"), webContent = { _, _, _ -> Text("WebView panel") }) { Text("Compose panel") }
            }
        }
        compose.onNodeWithText("Compose panel").assertIsDisplayed()
        compose.runOnIdle { settings = true }
        compose.waitUntil(5000) { compose.onAllNodesWithText("승인 패널: Compose → WebView").fetchSemanticsNodes().isNotEmpty() }
        compose.onNodeWithText("승인 패널: Compose → WebView").performClick()
        compose.waitUntil(5000) { compose.onAllNodesWithText("승인 패널: WebView → Compose").fetchSemanticsNodes().isNotEmpty() }
        compose.runOnIdle { settings = false }
        compose.waitUntil(5000) { compose.onAllNodesWithText("WebView panel").fetchSemanticsNodes().isNotEmpty() }
        compose.onNodeWithText("Compose panel").assertDoesNotExist()
        compose.runOnIdle { settings = true }
        compose.waitUntil(5000) { compose.onAllNodesWithText("승인 패널: WebView → Compose").fetchSemanticsNodes().isNotEmpty() }
        compose.onNodeWithText("승인 패널: WebView → Compose").performClick()
        compose.waitUntil(5000) { compose.onAllNodesWithText("승인 패널: Compose → WebView").fetchSemanticsNodes().isNotEmpty() }
        compose.runOnIdle { settings = false }
        compose.onNodeWithText("Compose panel").assertIsDisplayed()
    }
}
