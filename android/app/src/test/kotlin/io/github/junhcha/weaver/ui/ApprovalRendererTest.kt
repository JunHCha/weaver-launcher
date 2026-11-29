/** The debug selector starts in Compose and can return there after selecting WebView. */
package io.github.junhcha.weaver.ui

import androidx.compose.material3.Text
import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.v2.createComposeRule
import java.time.ZoneId
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class ApprovalRendererTest {
    @get:Rule val compose = createComposeRule()

    @Test fun debug_selector_can_return_to_compose() {
        compose.setContent {
            WeaverTheme { ApprovalRenderer({}, emptyMap(), ZoneId.of("Asia/Seoul")) { Text("Compose panel") } }
        }
        compose.onNodeWithText("Compose panel").assertIsDisplayed()
        compose.onNodeWithText("승인 패널: Compose → WebView").performClick()
        compose.onNodeWithText("승인 패널: WebView → Compose").performClick()
        compose.onNodeWithText("Compose panel").assertIsDisplayed()
    }
}
