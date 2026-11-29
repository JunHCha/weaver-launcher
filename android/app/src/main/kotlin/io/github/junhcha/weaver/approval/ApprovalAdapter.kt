package io.github.junhcha.weaver.approval

import android.content.Context
import android.util.Log
import android.os.SystemClock
import io.github.junhcha.weaver.BuildConfig
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import io.github.junhcha.weaver.courier.CourierRuntime
import io.github.junhcha.weaver.inbox.InboxDatabase
import io.github.junhcha.weaver.inbox.InboxRuntime
import io.github.junhcha.weaver.review.*
import io.github.junhcha.weaver.schema.*
import java.time.Instant
import java.time.ZoneId
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.serialization.Serializable

/** Renderer-neutral presentation data. Null risk means no supplied risk information, never inferred safety. */
@Serializable data class RiskInfo(val explanation: String)
@Serializable data class ApprovalPreview(val label: String, val title: String, val body: String)
@Serializable data class ApprovalRow(
    val packageId: String, val revision: Long, val title: String, val meta: String,
    val badge: String?, val readable: Boolean, val pendingReject: PendingReject?,
)
@Serializable data class ApprovalDocument(
    val review: ReviewPackage,
    val preview: ApprovalPreview,
    val risk: RiskInfo? = null,
)
@Serializable data class ApprovalInput(val answers: List<String>, val body: String, val feedback: String = "")
data class ApprovalSnapshot(val rows: List<ApprovalRow>)
data class ApprovalReviewState(val document: ApprovalDocument, val record: ReviewRecord?, val pending: PendingReject?)

/** UI projection shared by Compose and the bundled WebView; unreadable neighbors remain independently actionable. */
fun approvalRows(
    reviews: List<InboxDatabase.ReviewItem>, packages: Map<String, ReviewPackage?>,
    records: List<ReviewRecord>, pending: List<PendingReject>, counterparts: Map<String, String>, zone: ZoneId,
): List<ApprovalRow> = reviews.mapNotNull { item ->
    val p = packages[item.packageId]
    val record = records.firstOrNull { it.verdict.packageId == item.packageId && it.verdict.revision == item.revision }
    if (record != null && record.status != ReviewStatus.ERROR && record.status != ReviewStatus.CONFLICT) return@mapNotNull null
    val collected = p?.stageTimes?.get(Stage.COLLECT)?.let {
        runCatching { Instant.parse(it).atZone(zone).toLocalDate().let { d -> "${d.monthValue}/${d.dayOfMonth}" } }.getOrNull()
    }
    ApprovalRow(item.packageId, item.revision, p?.reviewTitle() ?: item.summary,
        listOfNotNull(counterparts[item.packageId], p?.sourceLabel(), collected).joinToString(" · "),
        when { p == null -> "문서 확인 필요"; item.revised -> "다시 확인"; record != null -> "전송 오류"; else -> null },
        p != null, pending.firstOrNull { it.packageId == item.packageId && it.revision == item.revision })
}

/** All disk/database operations run on IO, serialized with the existing durable review runtime. */
class ApprovalAdapter(context: Context) {
    private val context = context.applicationContext
    val changes = InboxRuntime.changes

    companion object {
        private val lastSnapshot = MutableStateFlow(ApprovalSnapshot(emptyList()))
        val snapshots: StateFlow<ApprovalSnapshot> = lastSnapshot
        @Volatile private var previewStates: Map<String, ApprovalReviewState> = emptyMap()
        fun cachedReview(packageId: String): ApprovalReviewState? = previewStates[packageId]
        internal fun resetForTests() {
            previewStates = emptyMap()
            lastSnapshot.value = ApprovalSnapshot(emptyList())
        }
    }

    suspend fun snapshot(counterparts: Map<String, String> = emptyMap(), zone: ZoneId = ZoneId.of("Asia/Seoul")): ApprovalSnapshot =
        withContext(Dispatchers.IO) {
            val start = SystemClock.elapsedRealtime()
            synchronized(CourierRuntime.lock) {
                val acquired = SystemClock.elapsedRealtime()
                try {
                    val items = InboxRuntime.reviews(context)
                    val packages = ReviewRuntime.openForInbox(context, items)
                    val records = ReviewRuntime.records(context)
                    val pending = ReviewRuntime.pendingRejects(context)
                    val rows = approvalRows(items, packages, records, pending, counterparts, zone)
                    previewStates = rows.mapNotNull { row -> packages[row.packageId]?.let { p ->
                        row.packageId to ApprovalReviewState(
                            ApprovalDocument(p, ApprovalPreview("반영할 본문 미리보기", p.reviewTitle(), p.draftBody)),
                            records.firstOrNull { it.verdict.packageId == p.packageId && it.verdict.revision == p.revision },
                            row.pendingReject,
                        )
                    } }.toMap()
                    ApprovalSnapshot(rows).also { lastSnapshot.value = it }
                } finally {
                    if (BuildConfig.DEBUG) Log.d("WeaverApproval", "snapshot lockWaitMs=${acquired - start} totalMs=${SystemClock.elapsedRealtime() - start}")
                }
            }
        }

    suspend fun getReview(packageId: String, expectedRevision: Long? = null): ApprovalReviewState = withContext(Dispatchers.IO) {
        val start = SystemClock.elapsedRealtime()
        synchronized(CourierRuntime.lock) {
            val acquired = SystemClock.elapsedRealtime()
            try {
                val p = current(packageId, expectedRevision)
                ApprovalReviewState(ApprovalDocument(p, ApprovalPreview("반영할 본문 미리보기", p.reviewTitle(), p.draftBody)),
                    ReviewRuntime.records(context).firstOrNull { it.verdict.packageId == packageId && it.verdict.revision == p.revision },
                    ReviewRuntime.pendingRejects(context).firstOrNull { it.packageId == packageId && it.revision == p.revision })
            } finally {
                if (BuildConfig.DEBUG) Log.d("WeaverApproval", "getReview lockWaitMs=${acquired - start} totalMs=${SystemClock.elapsedRealtime() - start}")
            }
        }
    }

    /** Answers and edits are submitted together through ReviewDraft's existing validation and durable queue. */
    suspend fun submit(document: ApprovalDocument, input: ApprovalInput, riskConfirmed: Boolean = false): ReviewRecord = withContext(Dispatchers.IO) {
        require(document.risk == null || riskConfirmed) { "위험 내용을 한 번 더 확인하세요" }
        synchronized(CourierRuntime.lock) {
            val p = current(document.review.packageId, document.review.revision)
            check(p == document.review) { "최신 문서를 다시 확인하세요" }
            check(ReviewRuntime.pendingRejects(context).none { it.packageId == p.packageId && it.revision == p.revision }) { "거절을 먼저 되돌리세요" }
            val action = if (input.body == p.draftBody) Verdict.Action.APPROVE else Verdict.Action.EDIT
            val verdict = ReviewDraft.verdict(p, input.answers, action, input.body, input.feedback)
            ReviewRuntime.submit(context, p, verdict)
            ReviewRuntime.records(context).first { it.verdict == verdict }
        }
    }

    suspend fun scheduleReject(packageId: String, expectedRevision: Long): PendingReject = withContext(Dispatchers.IO) {
        synchronized(CourierRuntime.lock) {
            val p = current(packageId, expectedRevision)
            ReviewRuntime.pendingRejects(context).firstOrNull { it.packageId == packageId && it.revision == expectedRevision }
                ?: ReviewRuntime.scheduleReject(context, p)
        }
    }

    /** Match the complete undo token, so an old screen cannot cancel a replacement revision or reservation. */
    suspend fun undoReject(entry: PendingReject): Boolean = withContext(Dispatchers.IO) { synchronized(CourierRuntime.lock) {
        val current = ReviewRuntime.pendingRejects(context).firstOrNull { it.packageId == entry.packageId }
        current == entry && ReviewRuntime.open(context, entry.packageId).revision == entry.revision &&
            ReviewRuntime.cancelReject(context, entry.packageId)
    } }
    suspend fun flushDueRejects(nowMs: Long = System.currentTimeMillis()): List<String> = withContext(Dispatchers.IO) { ReviewRuntime.flushDueRejects(context, nowMs) }
    suspend fun refresh() = withContext(Dispatchers.IO) { ReviewRuntime.retry(context) }

    private fun current(id: String, revision: Long?): ReviewPackage = ReviewRuntime.open(context, id).also {
        check(revision == null || it.revision == revision) { "최신 문서를 다시 확인하세요" }
    }
}
