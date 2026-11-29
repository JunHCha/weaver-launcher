/** Approval shows questions, preview and submission together; only an explicit risk requires confirmation. */
package io.github.junhcha.weaver.ui

import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.v2.createComposeRule
import io.github.junhcha.weaver.approval.*
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36], qualifiers = "w412dp-h900dp-mdpi")
class ApprovalPanelSpecificationTest {
    @get:Rule val compose = createComposeRule()

    @Test fun answersPreviewAndApproveShareOneScreen() {
        var input: ApprovalInput? = null
        var confirmed: Boolean? = null
        compose.setContent { WeaverTheme { ApprovalReviewContent(ApprovalPreviewFixtures.normal, onApprove = { value, confirmation -> input = value; confirmed = confirmation }) } }
        compose.onNodeWithText("승인").assertIsNotEnabled()
        compose.onNodeWithText("맞음").performClick()
        compose.onNodeWithText("11/18 수 13:30–14:00").assertIsDisplayed()
        compose.onNodeWithText("승인").assertIsDisplayed().performClick()
        assertEquals(listOf("맞음"), input!!.answers)
        assertEquals(false, confirmed)
        compose.onNodeWithText("한 번 더 확인").assertDoesNotExist()
    }

    @Test fun explicitRiskRequiresSecondConfirmation() {
        var submitted = false
        compose.setContent { WeaverTheme { ApprovalReviewContent(ApprovalPreviewFixtures.risky.withPinnedReview(ApprovalPreviewFixtures.normal.review), onApprove = { _, confirmed -> submitted = confirmed }) } }
        compose.onNodeWithText(ApprovalPreviewFixtures.risky.preview.title).assertIsDisplayed()
        compose.onNodeWithText("맞음").performClick()
        compose.onNodeWithText("승인").performClick()
        assertFalse(submitted)
        compose.onNodeWithText("한 번 더 확인").assertIsDisplayed()
        compose.onNodeWithText("그래도 승인").performClick()
        assertTrue(submitted)
    }

    @Test fun rejectionDoesNotRequireAnswers() {
        var rejected = false
        compose.setContent { WeaverTheme { ApprovalReviewContent(ApprovalPreviewFixtures.normal, onReject = { rejected = true }) } }
        compose.onNodeWithText("거절").performClick()
        assertTrue(rejected)
    }
}
