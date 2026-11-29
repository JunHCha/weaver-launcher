package io.github.junhcha.weaver.ui

import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.material3.Surface
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import io.github.junhcha.weaver.phone.SeoulZone
import io.github.junhcha.weaver.phone.StatusCounts
import io.github.junhcha.weaver.schema.*
import java.time.Instant

/** The v4 mockup's synthetic data, rendered through the actual list and document components. */
private val at = Instant.parse("2026-11-20T09:30:00Z")
private fun task(id: String, text: String, document: String, due: String) =
    TaskItem(id, 1, text, id, null, due, null, null, document, null)
private val tasks = listOf(
    task("t1", "게스트망 접속 키 1개 발급", "가나식품 상무 메일 이관", "오늘"),
    task("t2", "건강검진 예약 (대장내시경 가능 센터)", "2026년 건강검진 예약", "D-10"),
    task("t3", "임시 방화벽 룰 일주일 유효기간 등록", "10번 대역 방화벽 룰", "기한 없음"),
    task("t4", "임시망 임시 계정 삭제", "가나식품 상무 메일 이관", "12/20"),
)
private fun card(id: String, title: String, bullets: List<String>, counterpart: String, due: String? = null,
    time: String? = null, kind: String = "기록", count: Int = 1, day: String = "2026-11-20", shared: Int = 0): ResultCard {
    // Like the server: the counts are taken from the distinct sources (call sources first, then shared texts).
    val sources = (1..count).associate { "$id-$it" to "call" } + (1..shared).associate { "$id-s$it" to "share_text" }
    return ResultCard(id, day, id, "회사", title, bullets, 1, (count + shared).toLong(), listOf(counterpart), listOf("통화"), null, due, null, emptyList(), LinkTarget(LinkKind.DOCUMENT, id, null, null), false,
        occurredAt = time, kind = kind, channelCounts = sources.values.groupingBy { it }.eachCount().mapValues { it.value.toLong() },
        sourceChannels = sources)
}
private val today = listOf(
    card("mail", "가나식품 상무 메일 이관", listOf("게스트망 접속 키 발급 약속 (10–15분 내)", "임시망 임시 계정 발급 · 12/20 만료"), "이나무", time = "2026-11-20T07:42:00Z", kind = "요청", count = 2),
    card("family", "주말 가족 일정", listOf("21일 서준 방문", "지연: 10시 짐 맡김 → 11시 배"), "엄마", time = "2026-11-20T04:05:00Z", kind = "일정", shared = 1),
    card("epk", "다라설비 유지보수 보류", listOf("확인·등록 요청 완료", "18일 점검 결과 미수신"), "가온", time = "2026-11-20T02:20:00Z", kind = "결정"),
)
private val around = listOf(
    card("week-family", "지연 짐 맡기기 · 배 출발", emptyList(), "주말 가족 일정", "내일", kind = "일정", day = "2026-11-21"),
    card("health", "건강검진 기한", listOf("미예약 · 안내 센터는 대장내시경 불가"), "2026년 건강검진 예약", "D-10", kind = "요청", day = "2026-11-30"),
    card("ups", "마바전력 UPS 방문", listOf("출입 미승인으로 카드 발급 막힘", "계단실 개방 결과 미수신"), "가온", "2일 전", day = "2026-11-18"),
)
private fun bullet(id: String, text: String, task: TaskItem? = null) = DocBullet(id, text, emptyList(), task, null, null)
private val document = DocumentView(
    "mail", DocumentKind.PROJECT, "회사/infra/oa", "가나식품 상무 메일 이관", "2026-11-20", "회사/infra/oa", listOf(
        DocSection(DocSectionKind.CURRENT, "현재 상태", listOf(
            bullet("b1", "상무 M365 계정 미이관 → 기존 메일 접근 불가"),
            bullet("b2", "기존 PC에서 PST 내보내기로 결정"),
            bullet("b3", "게스트망 접속 키 발급 약속 (11/20)"),
        )),
        DocSection(DocSectionKind.REMAINING, "남은 일", listOf(
            bullet("b4", tasks[0].content, tasks[0]),
            bullet("b5", "임시망 임시 계정 등록 결과 확인 · 이나무"),
            bullet("b6", "12/20 임시망 임시 계정 삭제", tasks[3]),
        )),
        DocSection(DocSectionKind.CAUTIONS, "주의할 이력", listOf(
            bullet("b7", "11/20 임시망 임시 계정 등록은 이나무가 직접 함"),
            bullet("b8", "12/20 임시 계정 유효기간 끝 · 삭제 누락 시 잔존 계정"),
        )),
    ), emptyList(), "이나무", false, "0".repeat(64),
)

private val evidence = Evidence("mail", "b1", "상무 M365 계정 미이관 → 기존 메일 접근 불가",
    listOf(EvidenceThread("thread-1", "기록", "상무 M365 계정 미이관 · 기존 메일 접근 불가", "2026-11-19T23:10:00Z", "src_01ARZ3NDEKTSV4RRFFQ69G5FAV", "이나무 통화")),
    listOf(EvidenceSource("src_01ARZ3NDEKTSV4RRFFQ69G5FAV", "이나무 통화", "call", "2026-11-20T14:10:00+09:00", "상무님이 가나식품에서 오셨는데 M365 계정이 아직 이관이 안 돼서 예전 메일을 못 보세요. 그래서 예전 PC에서...", false)))

@Composable
private fun MockupNow(expanded: Boolean) {
    NowScreen(view = null, counts = StatusCounts(2, 1, 0), now = at, connected = true, onOpenSettings = {},
        approvalContent = { ApprovalListContent(ApprovalPreviewFixtures.rows) },
        lastSyncAt = Instant.parse("2026-11-20T09:22:00Z").toEpochMilli(),
        results = { NowResults(tasks, today, around, {}, {}, {}, SeoulZone, at, selectedDocumentId = if (expanded) "mail" else null) })
}

@Composable
fun ApprovalMockupGolden(expanded: Boolean) {
    WeaverTheme {
        Surface {
            Column(Modifier.fillMaxSize()) {
                Box(Modifier.weight(1f)) {
                    TwoPane(list = { MockupNow(expanded) },
                        detail = if (expanded) ({ Column { DocumentSegments(false, "문서", {}, compact = true); DocumentScreen(document, {}, {}, {}, focus = "b1", inlineEvidenceBullet = "b1", inlineEvidence = { InlineEvidence(EvidenceLoad.Ready(evidence), {}, true) }) } }) else null,
                        emptyDetail = "승인 대기")
                }
                BottomTabs(PhoneTab.NOW) {}
            }
        }
    }
}

@Composable
fun ApprovalReviewGolden() {
    WeaverTheme {
        Surface {
            Column(Modifier.fillMaxSize()) {
                Box(Modifier.weight(1f)) { ApprovalReviewContent(ApprovalPreviewFixtures.normal, onClose = {}) }
                BottomTabs(PhoneTab.NOW) {}
            }
        }
    }
}
