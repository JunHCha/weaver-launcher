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
        val changes = (1..50).map { n -> Alert(2, "alt_" + n.toString().padStart(26, '0'), "wiki:page1", "wiki-overwrite", "원래 메시지", "2026-11-29T12:00:00Z") }
        val db = InboxDatabase(context)
        db.reconcile(emptyList(), changes, emptySet(), 1L, "test", false)
        val groups = groupChangeAlerts(db.alerts())
        assertEquals(1, groups.size)
        val page = WikiPage("page1", "샘플 연락 요약", TagKind.TOPIC, updated = LocalDate.of(2026, 11, 29), body = "")
        var opened: String? = null
        compose.activity.setContent {
            WeaverTheme { ChangeAlertsContent(groups, listOf(page), emptyList(), { opened = it }, {}, { group ->
                db.dismissAll(group.items, 2L)
            }) }
        }
        compose.onAllNodesWithText("샘플 연락 요약").assertCountEquals(1)
        compose.onNodeWithText("50회", substring = true).assertExists()
        compose.onNodeWithText("샘플 연락 요약").performClick()
        assertEquals("page1", opened)
        compose.onNodeWithText("확인").performClick()
        assertTrue(db.alerts().isEmpty())
        db.close()
    }

    private fun alert(n: Int, pkg: String, thread: String, at: String = "2026-11-29T12:00:00Z") =
        InboxDatabase.AlertItem("alt_" + n.toString().padStart(26, '0'), pkg, thread, "서버 원문 $n", at, false, "s")

    private fun render(groups: List<ChangeAlertGroup>, pages: List<WikiPage>, onDocument: (String) -> Unit = {}) =
        compose.activity.setContent { WeaverTheme { ChangeAlertsContent(groups, pages, emptyList(), onDocument, {}, {}) } }

    @Test fun missingDocumentShowsFixedTextAndOnlyConfirms() {
        var opened: String? = null
        render(groupChangeAlerts(listOf(alert(1, "wiki:gone", "wiki-overwrite"))), emptyList()) { opened = it }
        compose.onNodeWithText("삭제되었거나 아직 불러오지 못한 문서의 변경이에요. 확인하면 사라져요").performClick()
        assertNull(opened)
        compose.onNodeWithText("서버 원문 1").assertDoesNotExist()
        compose.onNodeWithText("확인").assertExists()
    }

    @Test fun onlyOverwriteAlertsSayTheEditWasReverted() {
        val page = WikiPage("page1", "샘플 연락 요약", TagKind.TOPIC, updated = LocalDate.of(2026, 11, 29), body = "")
        render(groupChangeAlerts(listOf(alert(1, "wiki:page1", "wiki-updated"))), listOf(page))
        compose.onNodeWithText("문서가 바뀌었어요. 내용을 확인해 주세요.").assertExists()
        compose.onNodeWithText("직접 수정한 내용이 되돌려졌어요", substring = true).assertDoesNotExist()
    }

    @Test fun anAlertWithAnUnreadableTimeIsSkippedWithoutHidingOthers() {
        val groups = groupChangeAlerts(listOf(alert(1, "wiki:page1", "wiki-overwrite", "어제쯤"), alert(2, "wiki:page2", "wiki-overwrite", "2026-11-29T21:00:00+09:00")))
        assertEquals(listOf("wiki:page2"), groups.map { it.latest.packageId })
    }

    @Test fun differentDocumentsStayAsSeparateRows() {
        val pages = listOf("page1" to "샘플 연락 요약", "page2" to "샘플 일정 정리").map { (id, title) ->
            WikiPage(id, title, TagKind.TOPIC, updated = LocalDate.of(2026, 11, 29), body = "") }
        val groups = groupChangeAlerts(listOf(alert(1, "wiki:page1", "wiki-overwrite").copy(message = "같은 문장"), alert(2, "wiki:page2", "wiki-overwrite").copy(message = "같은 문장")))
        assertEquals(2, groups.size)
        render(groups, pages)
        compose.onNodeWithText("샘플 연락 요약").assertExists()
        compose.onNodeWithText("샘플 일정 정리").assertExists()
    }

    @Test fun structuredFieldsDescribeTheLatestChange() {
        val page = WikiPage("page1", "이전 제목", TagKind.TOPIC, updated = LocalDate.of(2026, 11, 29), body = "")
        val item = alert(1, "wiki:page1", "wiki-overwrite").copy(subjectTitle = "새 제목", occurrences = 4, lastAt = "2026-11-30T12:00:00Z")
        val groups = groupChangeAlerts(listOf(item))
        assertEquals(java.time.Instant.parse("2026-11-30T12:00:00Z"), groups.single().latestAt)
        render(groups, listOf(page))
        compose.onNodeWithText("새 제목").assertExists()
        compose.onNodeWithText("4회", substring = true).assertExists()
    }

    @Test fun settingsDoesNotShowDuplicateLists() {
        compose.activity.setContent { WeaverTheme { ToolsScreen() } }
        compose.onNodeWithText("스크립트 미공유 통화").assertDoesNotExist()
        compose.onNodeWithText("Shepherd 통화 목록").assertDoesNotExist()
        compose.onNodeWithText("검토 대기 문서 없음").assertDoesNotExist()
        compose.onNodeWithText("동기화 새로고침").assertDoesNotExist()
    }
}
