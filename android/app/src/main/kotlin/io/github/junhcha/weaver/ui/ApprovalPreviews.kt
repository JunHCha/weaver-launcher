package io.github.junhcha.weaver.ui

import androidx.compose.foundation.layout.*
import androidx.compose.material3.Surface
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.tooling.preview.Preview
import androidx.compose.ui.unit.dp
import io.github.junhcha.weaver.approval.*
import io.github.junhcha.weaver.schema.*

/** Synthetic v4 content, using the current three-choice ReviewPackage contract. No device data or IO. */
object ApprovalPreviewFixtures {
    private val review = ReviewPackage(2, "approval-v4-normal", "src_00000000000000000000000000", 1,
        "다라설비 UPS 정기점검 방문\n11/18 수 13:30–14:00", listOf(Question("방문 시간은 13:30–14:00이 맞나요?", "방문 시간 확인", listOf("맞음", "다름", "모르겠음"))),
        Stage.REVIEW, emptyMap(), "시간은 한 시 반에서 두 시 사이로 잡을게요. 출입 신청은 저희 쪽에서 미리 올려 두겠습니다.", "call", "다라설비 UPS 정기점검 방문")
    val normal = ApprovalDocument(review, ApprovalPreview("캘린더에 이렇게 등록돼요", review.title, "11/18 수 13:30–14:00"))
    val risky = ApprovalDocument(review.copy(packageId = "approval-v4-risk", title = "가상은행 펌뱅킹 1호기 원복", questions = listOf(Question("원복 대상은 1호기뿐이 맞나요?", "대상 확인", listOf("맞음", "다름", "모르겠음")))),
        ApprovalPreview("캘린더에 이렇게 등록돼요", "펌뱅킹 1호기 원복 작업", "11/21 토 22:00–22:30"), RiskInfo("원복하면 11/19 변경이 모두 사라지고 되돌릴 수 없어요. 점검 창 밖이면 서비스가 끊길 수 있어요."))
    val rows = listOf(ApprovalRow(review.packageId, 1, review.title, "가온 · 통화 · 11/18", null, true, null),
        ApprovalRow(risky.review.packageId, 1, risky.review.title, "공유 메모 · 11/19", "다시 확인", true, null))
}

@Preview(widthDp = 412, heightDp = 900)
@Composable fun ApprovalPanelPreview() { WeaverTheme { Surface { ApprovalReviewContent(ApprovalPreviewFixtures.normal) } } }
@Preview(widthDp = 412)
@Composable fun ApprovalEmptyPreview() { WeaverTheme { Surface { Column(Modifier.padding(16.dp)) { ApprovalListContent(emptyList(), showEmpty = true) } } } }
@Preview(widthDp = 412)
@Composable fun ApprovalMultiplePreview() { WeaverTheme { Surface { Column(Modifier.padding(16.dp)) { ApprovalListContent(ApprovalPreviewFixtures.rows) } } } }
@Preview(widthDp = 412)
@Composable fun ApprovalSwipePreview() { WeaverTheme { Surface { Column(Modifier.padding(16.dp)) { ApprovalListContent(ApprovalPreviewFixtures.rows, swipeOffset = -64f) } } } }
@Preview(widthDp = 412, heightDp = 900)
@Composable fun ApprovalRiskPreview() { WeaverTheme { Surface { ApprovalReviewContent(ApprovalPreviewFixtures.risky, initiallyConfirmRisk = true) } } }
@Preview(widthDp = 900, heightDp = 900)
@Composable fun ApprovalExpandedPreview() { WeaverTheme { Surface { TwoPane(list = { Column(Modifier.padding(16.dp)) { ApprovalListContent(ApprovalPreviewFixtures.rows) } }, detail = { ApprovalReviewContent(ApprovalPreviewFixtures.normal) }, emptyDetail = "승인 대기") } } }
