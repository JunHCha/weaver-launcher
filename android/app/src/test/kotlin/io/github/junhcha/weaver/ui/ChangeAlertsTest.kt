/** The now tab groups identical changes, opens their document, and acknowledges the complete group. */
package io.github.junhcha.weaver.ui

import androidx.activity.compose.setContent
import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.v2.createAndroidComposeRule
import io.github.junhcha.weaver.MainActivity
import io.github.junhcha.weaver.inbox.InboxDatabase
import io.github.junhcha.weaver.phone.TagKind
import io.github.junhcha.weaver.phone.WikiPage
import io.github.junhcha.weaver.schema.Alert
import java.time.LocalDate
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class ChangeAlertsTest {
    @get:Rule val compose = createAndroidComposeRule<MainActivity>()

    @Test fun repeatedChangesOpenTheDocumentAndConfirmEveryOccurrence() {
        val context = compose.activity.applicationContext
        java.io.File(context.filesDir, "inbox.sqlite3").delete()
        val changes = (1..50).map { n -> Alert(2, "alt_" + n.toString(16).padStart(32, '0'), "wiki:page1", "wiki-overwrite", "원래 메시지", "2026-11-29T12:00:00Z") }
        val db = InboxDatabase(context)
        db.reconcile(emptyList(), changes, emptySet(), 1L, "test", false)
        val groups = groupChangeAlerts(db.alerts())
        assertEquals(1, groups.size)
        val page = WikiPage("page1", "사람별 연락", TagKind.TOPIC, updated = LocalDate.of(2026, 11, 29), body = "")
        var opened: String? = null
        compose.activity.setContent {
            WeaverTheme { ChangeAlertsContent(groups, listOf(page), emptyList(), { opened = it }, {}, { group ->
                group.items.forEach { db.dismiss(it.alertId, 2L, it.serverId) }
            }) }
        }
        compose.onAllNodesWithText("사람별 연락").assertCountEquals(1)
        compose.onNodeWithText("50회", substring = true).assertExists()
        compose.onNodeWithText("사람별 연락").performClick()
        assertEquals("page1", opened)
        compose.onNodeWithText("확인").performClick()
        assertTrue(db.alerts().isEmpty())
        db.close()
    }

    @Test fun settingsDoesNotShowDuplicateLists() {
        compose.activity.setContent { WeaverTheme { ToolsScreen() } }
        compose.onNodeWithText("스크립트 미공유 통화").assertDoesNotExist()
        compose.onNodeWithText("Shepherd 통화 목록").assertDoesNotExist()
        compose.onNodeWithText("검토 대기 문서 없음").assertDoesNotExist()
        compose.onNodeWithText("동기화 새로고침").assertDoesNotExist()
    }
}
