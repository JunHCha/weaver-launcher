/**
 * On the current UI, a review received through the change feed appears in 승인 대기 even when a
 * neighboring package is malformed. Opening it and approving sends its exact revision and ETag.
 * The UI says 답변을 반영하고 있습니다 first, then 답변이 반영되었습니다 after server confirmation.
 */
package io.github.junhcha.weaver.acceptance

import android.content.Context
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.MaterialTheme
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.test.core.app.ApplicationProvider
import io.github.junhcha.weaver.courier.CourierDatabase
import io.github.junhcha.weaver.courier.CourierRuntime
import io.github.junhcha.weaver.review.ReviewRuntime
import io.github.junhcha.weaver.review.ReviewStatus
import io.github.junhcha.weaver.specification.MobileWorld
import io.github.junhcha.weaver.specification.ReviewScenario
import io.github.junhcha.weaver.transport.Fx
import io.github.junhcha.weaver.transport.TransportRuntime
import io.github.junhcha.weaver.ui.ApprovalSection
import io.github.junhcha.weaver.ui.ReviewPanel
import io.github.junhcha.weaver.ui.WeaverTheme
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36], qualifiers = "w411dp-h1600dp-xhdpi")
class ReviewApprovalAcceptanceTest {
    @get:Rule val compose = createComposeRule()

    @Test fun feedReviewCanBeApprovedAndAppliedDespiteAnUnreadableNeighbor() {
        val context = ApplicationProvider.getApplicationContext<Context>()
        io.github.junhcha.weaver.approval.ApprovalAdapter.resetForTests()
        MobileWorld(context, ReviewScenario.pendingWithUnreadablePackage()).use { world ->
            world.pairForReviews()
            world.synchronize()
            assertNull(MobileWorld.io { CourierRuntime.tree(context) })
            assertEquals(ReviewScenario.cursor, MobileWorld.io { TransportRuntime.feedStore(context).load().checkpointed })
            assertTrue(MobileWorld.io { CourierDatabase(context).use { db -> db.diagnostics().any { ReviewScenario.badPackage in it } } })
            compose.setContent { MaterialTheme { WeaverTheme {
                var selected by remember { mutableStateOf<String?>(null) }
                Column(Modifier.verticalScroll(rememberScrollState())) {
                    if (selected == null) ApprovalSection({ selected = it })
                    else ReviewPanel(selected!!, onClose = { selected = null })
                }
            } } }
            compose.waitUntil(10_000) { compose.onAllNodesWithTag("approval-row-${Fx.pkg}").fetchSemanticsNodes().isNotEmpty() }
            compose.onNodeWithTag("approval-row-${Fx.pkg}").performClick()
            awaitText("승인")
            compose.onNodeWithText("승인", useUnmergedTree = true).performScrollTo().performClick()
            compose.waitUntil(10_000) { MobileWorld.io { ReviewRuntime.records(context).isNotEmpty() } }
            awaitText("답변을 반영하고 있습니다")
            world.synchronize()
            assertEquals(ReviewStatus.SENT, MobileWorld.io { ReviewRuntime.records(context).single().status })
            world.synchronize()
            assertEquals(ReviewStatus.APPLIED, MobileWorld.io { ReviewRuntime.records(context).single().status })
            awaitText("답변이 반영되었습니다")
            val verdicts = world.server.recordedRequests().filter { it.method == "PUT" && it.path.endsWith("/verdict") }
            assertEquals("approval is sent once while its operation is polled", 1, verdicts.size)
            val verdict = io.github.junhcha.weaver.schema.WeaverCodec.json.decodeFromString<io.github.junhcha.weaver.schema.Verdict>(verdicts.single().body)
            assertEquals(Fx.verdict, verdict)
            val paths = world.server.recordedRequests().map { it.path }
            listOf("/mobile/v1/changes", "/mobile/v1/reviews", "/mobile/v1/reviews/${ReviewScenario.badPackage}/revisions/1",
                "/mobile/v1/reviews/${Fx.pkg}/revisions/1").forEach { assertTrue("$it was requested", it in paths) }
            assertTrue(paths.indexOf("/mobile/v1/changes") < paths.indexOf("/mobile/v1/reviews"))
            assertTrue(paths.indexOf("/mobile/v1/reviews/${ReviewScenario.badPackage}/revisions/1") < paths.indexOf("/mobile/v1/reviews/${Fx.pkg}/revisions/1"))
        }
    }

    private fun awaitText(text: String) = compose.waitUntil(10_000) {
        compose.onAllNodesWithText(text).fetchSemanticsNodes().isNotEmpty()
    }
}
