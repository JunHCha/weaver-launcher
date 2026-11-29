package io.github.junhcha.weaver.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.defaultMinSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.offset
import androidx.compose.ui.draw.drawBehind
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.SwipeToDismissBox
import androidx.compose.material3.SwipeToDismissBoxValue
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.rememberSwipeToDismissBoxState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.CustomAccessibilityAction
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.customActions
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import io.github.junhcha.weaver.inbox.InboxDatabase
import io.github.junhcha.weaver.inbox.InboxRuntime
import io.github.junhcha.weaver.phone.SeoulZone
import io.github.junhcha.weaver.review.PendingReject
import io.github.junhcha.weaver.review.ReviewRecord
import io.github.junhcha.weaver.review.ReviewRuntime
import io.github.junhcha.weaver.review.ReviewStatus
import io.github.junhcha.weaver.review.reviewTitle
import io.github.junhcha.weaver.review.sourceLabel
import io.github.junhcha.weaver.schema.ReviewPackage
import io.github.junhcha.weaver.schema.Stage
import java.time.Instant
import java.time.ZoneId
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

typealias ApprovalRow = io.github.junhcha.weaver.approval.ApprovalRow

/** Rows still waiting on the human. A package with a sent or applied record is done; only failed sends stay. */
fun approvalRows(
    reviews: List<InboxDatabase.ReviewItem>,
    packages: Map<String, ReviewPackage?>,
    records: List<ReviewRecord>,
    pending: List<PendingReject>,
    counterparts: Map<String, String>,
    zone: ZoneId,
): List<ApprovalRow> = io.github.junhcha.weaver.approval.approvalRows(reviews, packages, records, pending, counterparts, zone)

/** Top of the "지금" tab: tap opens the review, swiping left rejects with a five second undo. */
@Composable
fun ApprovalSection(onReview: (String) -> Unit, counterparts: Map<String, String> = emptyMap(), zone: ZoneId = SeoulZone) {
    val context = LocalContext.current.applicationContext
    val scope = rememberCoroutineScope()
    val adapter = remember(context) { io.github.junhcha.weaver.approval.ApprovalAdapter(context) }
    val changes by adapter.changes.collectAsState()
    val snapshot by io.github.junhcha.weaver.approval.ApprovalAdapter.snapshots.collectAsState()
    val rows = snapshot.rows
    androidx.compose.runtime.SideEffect {
        if (io.github.junhcha.weaver.BuildConfig.DEBUG) android.util.Log.d("WeaverApproval", "ApprovalSection recomposed")
    }
    androidx.compose.runtime.DisposableEffect(Unit) {
        if (io.github.junhcha.weaver.BuildConfig.DEBUG) android.util.Log.d("WeaverApproval", "ApprovalSection entered composition")
        onDispose { if (io.github.junhcha.weaver.BuildConfig.DEBUG) android.util.Log.d("WeaverApproval", "ApprovalSection left composition") }
    }
    var error by remember { mutableStateOf<String?>(null) }
    LaunchedEffect(changes, counterparts, zone) {
        runCatching { adapter.snapshot(counterparts, zone) }
            .onSuccess { error = null }.onFailure { error = "승인 목록을 읽을 수 없습니다" }
    }
    val pending = rows.mapNotNull { it.pendingReject }
    LaunchedEffect(pending) {
        pending.forEach { entry -> launch {
            delay((entry.fireAt - System.currentTimeMillis()).coerceAtLeast(0))
            try { adapter.flushDueRejects(maxOf(System.currentTimeMillis(), entry.fireAt)) }
            catch (cancel: kotlinx.coroutines.CancellationException) { throw cancel }
            catch (failure: Exception) { error = "거절 전송을 다시 시도해 주세요" }
        } }
    }
    ApprovalListContent(rows, onReview = { onReview(it.packageId) }, onReject = { row ->
        scope.launch { runCatching { adapter.scheduleReject(row.packageId, row.revision) }
            .onFailure { error = it.message ?: "거절 예약 실패" } }
    }, onUndo = { entry -> scope.launch { runCatching { adapter.undoReject(entry) }
        .onFailure { error = "되돌리기 실패" } } })
    error?.let { Muted(it) }
}

/** Pure list renderer shared by previews and the live panel. Empty live lists keep their section hidden. */
@Composable
fun ApprovalListContent(
    rows: List<ApprovalRow>, onReview: (ApprovalRow) -> Unit = {}, onReject: (ApprovalRow) -> Unit = {},
    onUndo: (PendingReject) -> Unit = {}, showEmpty: Boolean = false, swipeOffset: Float = 0f,
) {
    if (rows.isEmpty() && !showEmpty) return
    val waiting = rows.filter { it.pendingReject == null }
    Column(Modifier.fillMaxWidth().testTag("approval-section"), verticalArrangement = Arrangement.spacedBy(6.dp)) {
        Row(Modifier.fillMaxWidth().padding(top = 14.dp), verticalAlignment = Alignment.CenterVertically) {
            Text("승인 대기 ${waiting.size}", Modifier.weight(1f), style = MaterialTheme.typography.titleSmall, color = WeaverTokens.indigo)
            Text("‹ 밀어서 거절", style = MaterialTheme.typography.bodySmall, color = WeaverTokens.muted)
        }
        if (rows.isEmpty()) Muted("승인 대기 중인 문서가 없습니다")
        waiting.forEachIndexed { index, row -> key(row.packageId, row.revision) {
            ApprovalRowView(row, { onReview(row) }, { onReject(row) }, if (index == 0) swipeOffset else 0f)
        } }
        rows.filter { it.pendingReject != null }.forEach { row -> key(row.packageId, row.revision) {
            val entry = row.pendingReject!!
            var expired by remember(entry) { mutableStateOf(false) }
            LaunchedEffect(entry) { delay((entry.fireAt - System.currentTimeMillis()).coerceAtLeast(0)); expired = true }
            RejectToast(row.title, !expired) { onUndo(entry) }
        } }
    }
}

@Composable
private fun ApprovalRowView(row: ApprovalRow, onReview: () -> Unit, onReject: () -> Unit, swipeOffset: Float = 0f) {
    // The state outlives recompositions, so it must call the latest row and callback, not the first composed ones.
    val currentRow by rememberUpdatedState(row)
    val currentReject by rememberUpdatedState(onReject)
    val state = rememberSwipeToDismissBoxState(confirmValueChange = { value ->
        if (value == SwipeToDismissBoxValue.EndToStart && currentRow.readable) currentReject()
        false // the row leaves once the pending entry loads, so the state always snaps back
    })
    SwipeToDismissBox(
        state, enableDismissFromStartToEnd = false, enableDismissFromEndToStart = row.readable,
        backgroundContent = {
            Box(Modifier.fillMaxWidth().background(WeaverTokens.line, RoundedCornerShape(WeaverTokens.number("radius.row").dp)).padding(end = 16.dp), contentAlignment = Alignment.CenterEnd) {
                Text("거절", style = MaterialTheme.typography.labelLarge, color = WeaverTokens.muted)
            }
        },
    ) {
        Surface(
            modifier = Modifier.offset(x = swipeOffset.dp).testTag("approval-row-${row.packageId}").defaultMinSize(minHeight = 48.dp)
                .clickable(role = Role.Button, onClick = onReview)
                .semantics { if (row.readable) customActions = listOf(CustomAccessibilityAction("거절") { onReject(); true }) },
            color = WeaverTokens.surface, shape = RoundedCornerShape(WeaverTokens.number("radius.row").dp),
            border = androidx.compose.foundation.BorderStroke(1.dp, WeaverTokens.line),
        ) {
            Column(Modifier.drawBehind { drawRect(WeaverTokens.request.color, size = androidx.compose.ui.geometry.Size(WeaverTokens.number("layout.kindBand").dp.toPx(), size.height)) }.padding(start = 15.dp, end = 28.dp, top = 9.dp, bottom = 9.dp), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Text(row.title, style = MaterialTheme.typography.titleSmall, maxLines = 1, overflow = TextOverflow.Ellipsis)
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text(row.meta, Modifier.weight(1f), style = MaterialTheme.typography.bodySmall, color = WeaverTokens.muted, maxLines = 1, overflow = TextOverflow.Ellipsis)
                    row.badge?.let {
                        Text(it, Modifier.border(1.dp, WeaverTokens.request.color, RoundedCornerShape(4.dp)).padding(horizontal = 6.dp),
                            style = MaterialTheme.typography.labelSmall, color = WeaverTokens.request.color)
                    }
                }
            }
            Box(Modifier.fillMaxWidth().padding(end = 10.dp), contentAlignment = Alignment.CenterEnd) { Text("‹‹", color = WeaverTokens.muted, style = MaterialTheme.typography.bodySmall.copy(fontSize = 14.sp, letterSpacing = (-1).sp)) }
        }
    }
}

@Composable
private fun RejectToast(title: String, undoable: Boolean, onUndo: () -> Unit) {
    Surface(Modifier.semantics { liveRegion = LiveRegionMode.Polite }, color = WeaverTokens.ink, shape = RoundedCornerShape(WeaverTokens.number("radius.row").dp)) {
        Row(Modifier.padding(start = 12.dp), verticalAlignment = Alignment.CenterVertically) {
            Text("‘$title’ 거절함 · Fabric·Wiki에 반영 안 함", Modifier.weight(1f), style = MaterialTheme.typography.labelMedium, color = WeaverTokens.surface)
            if (undoable) TextButton(onClick = onUndo, Modifier.defaultMinSize(minHeight = 48.dp)) { Text("되돌리기", color = WeaverTokens.surface) }
        }
    }
}
