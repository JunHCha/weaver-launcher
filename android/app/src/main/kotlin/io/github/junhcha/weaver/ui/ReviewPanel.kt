package io.github.junhcha.weaver.ui

import androidx.compose.foundation.text.ClickableText
import androidx.compose.ui.platform.LocalUriHandler
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.style.TextDecoration
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.unit.dp
import io.github.junhcha.weaver.approval.*
import io.github.junhcha.weaver.review.*
import io.github.junhcha.weaver.schema.ReviewPackage
import io.github.junhcha.weaver.schema.WeaverCodec
import kotlinx.coroutines.*

/** Native host owns durable commands; the content below is a renderer over immutable UI data. */
@Composable
fun ReviewPanel(
    id: String, onSubmitted: () -> Unit = {}, onBusyChanged: (Boolean) -> Unit = {},
    showCloseButton: Boolean = true, wide: Boolean = false, onClose: () -> Unit,
) {
    val context = LocalContext.current.applicationContext
    val adapter = remember(context) { ApprovalAdapter(context) }
    val scope = rememberCoroutineScope()
    val started = remember(id) { android.os.SystemClock.elapsedRealtime() }
    val cached = remember(id) { ApprovalAdapter.cachedReview(id) }
    var loggedFirstDraw by remember(id) { mutableStateOf(false) }
    androidx.compose.runtime.SideEffect {
        if (!loggedFirstDraw) {
            loggedFirstDraw = true
            if (io.github.junhcha.weaver.BuildConfig.DEBUG) android.util.Log.d("WeaverApproval",
                "ReviewPanel firstDrawMs=${android.os.SystemClock.elapsedRealtime() - started} cached=${cached != null}")
        }
    }
    val changes by adapter.changes.collectAsState()
    var snapshot by rememberSaveable(id, key = "review-snapshot") { mutableStateOf<String?>(null) }
    val pinned = remember(snapshot) { snapshot?.let { runCatching { WeaverCodec.json.decodeFromString<ReviewPackage>(it) }.getOrNull() } }
    var state by remember(id) { mutableStateOf<ApprovalReviewState?>(null) }
    var error by remember(id) { mutableStateOf<String?>(null) }
    var busy by remember(id) { mutableStateOf(false) }
    var vault by remember { mutableStateOf("") }
    LaunchedEffect(id, changes) {
        do {
            runCatching { adapter.getReview(id) }.onSuccess {
                state = it; error = null
                if (snapshot == null) snapshot = WeaverCodec.encode(it.document.review)
            }.onFailure { state = null; error = "문서를 읽을 수 없습니다. 최신 문서를 확인하세요." }
            vault = withContext(Dispatchers.IO) { context.getSharedPreferences("review-settings", android.content.Context.MODE_PRIVATE).getString("vault", "").orEmpty() }
            delay(5_000)
        } while (isActive)
    }
    val fresh = state
    val approvals by ApprovalAdapter.snapshots.collectAsState()
    if (fresh == null || pinned == null) {
        val row = approvals.rows.firstOrNull { it.packageId == id }
        Column {
            val preview = cached?.document?.preview
            if (preview != null) {
                Text(preview.title)
                Text(preview.body)
            } else row?.let { Text(it.title); if (it.meta.isNotEmpty()) Text(it.meta) }
            Text(error ?: "불러오는 중")
        }
        return
    }
    val p = pinned
    val document = fresh.document.withPinnedReview(p)
    val enabled = !busy && fresh?.document?.review == p && fresh.record == null && fresh.pending == null
    fun command(block: suspend () -> Unit) {
        if (busy) return
        busy = true; onBusyChanged(true); error = null
        scope.launch {
            try { block() } catch (cancel: CancellationException) { throw cancel }
            catch (failure: Exception) { error = failure.message ?: "요청을 저장할 수 없습니다" }
            finally { busy = false; onBusyChanged(false) }
        }
    }
    ApprovalReviewContent(
        document, enabled = enabled, onApprove = { input, confirmed -> command {
            val record = adapter.submit(document, input, confirmed)
            state = fresh?.copy(record = record)
            onSubmitted()
        } }, onReject = { command {
            val pending = adapter.scheduleReject(p.packageId, p.revision)
            state = fresh?.copy(pending = pending)
            onSubmitted()
        } }, onClose = if (showCloseButton) onClose else null,
        message = error ?: fresh?.record?.status?.reviewLabel() ?: if (fresh?.document?.review != p) "최신 문서를 다시 확인하세요" else null,
        pending = fresh?.pending, onUndo = { entry -> command {
            if (adapter.undoReject(entry)) state = fresh?.copy(pending = null)
            else error = "거절 전송 중입니다"
        } }, footer = {
            fresh?.record?.let { if (it.status in setOf(ReviewStatus.ERROR, ReviewStatus.PENDING))
                TextButton(onClick = { command { adapter.refresh() } }) { Text("재시도") } }
            ReviewCalendarSlot()
            if (wikiLinks(p.draftBody, vault).isNotEmpty()) {
                var links by remember { mutableStateOf(false) }
                TextButton(onClick = { links = !links }) { Text("문서 링크 열기") }
                if (links) {
                    OutlinedTextField(vault, onValueChange = { value -> vault = value; scope.launch(Dispatchers.IO) {
                        context.getSharedPreferences("review-settings", android.content.Context.MODE_PRIVATE).edit().putString("vault", value).apply()
                    } }, label = { Text("Obsidian 볼트 이름") })
                    wikiLinks(p.draftBody, vault).forEach { WikiText(p.draftBody.substring(it.start, it.end), vault) }
                }
            }
        },
    )
}

internal fun ApprovalDocument.withPinnedReview(review: ReviewPackage): ApprovalDocument = copy(review = review)

/** One screen: questions, preview, source disclosure and a persistent primary action. */
@OptIn(ExperimentalLayoutApi::class)
@Composable
fun ApprovalReviewContent(
    document: ApprovalDocument, enabled: Boolean = true,
    onApprove: (ApprovalInput, Boolean) -> Unit = { _, _ -> }, onReject: () -> Unit = {}, onClose: (() -> Unit)? = null,
    message: String? = null, pending: PendingReject? = null, onUndo: (PendingReject) -> Unit = {},
    initiallyConfirmRisk: Boolean = false, footer: @Composable () -> Unit = {},
) {
    val p = document.review
    var answers by rememberSaveable(p.packageId, p.revision, key = "review-answers") { mutableStateOf(ArrayList(List(p.questions.size) { "" })) }
    var body by rememberSaveable(p.packageId, p.revision, key = "review-body") { mutableStateOf(p.draftBody) }
    var feedback by rememberSaveable(p.packageId, p.revision, key = "review-feedback") { mutableStateOf("") }
    var editing by rememberSaveable(p.packageId, key = "review-editing") { mutableStateOf(false) }
    var source by rememberSaveable(p.packageId, key = "review-source") { mutableStateOf(false) }
    var confirm by rememberSaveable(p.packageId, p.revision) { mutableStateOf(initiallyConfirmRisk) }
    val shape = RoundedCornerShape(8.dp)
    val ready = enabled && body.isNotBlank() && answers.size == p.questions.size && answers.all { it.isNotBlank() }
    BoxWithConstraints(Modifier.fillMaxWidth()) {
        val bounded = constraints.hasBoundedHeight
        val sideBySide = maxWidth >= 700.dp
        Column(if (bounded) Modifier.fillMaxSize() else Modifier.fillMaxWidth()) {
            val contentModifier = if (bounded) Modifier.weight(1f).verticalScroll(rememberScrollState()) else Modifier
            Column(contentModifier.padding(20.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                onClose?.let { TextButton(onClick = it) { Text("‹ 지금") } }
                Text(p.reviewTitle(), style = MaterialTheme.typography.titleLarge)
                Text("${p.sourceLabel()} · 승인 대기", style = MaterialTheme.typography.bodySmall, color = WeaverTokens.muted)
                val questions: @Composable () -> Unit = {
                    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                        if (p.questions.isEmpty()) Muted("확인할 질문 없음")
                        p.questions.forEachIndexed { index, q ->
                            Text(q.question, style = MaterialTheme.typography.bodyLarge)
                            FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                                q.choices.forEach { choice ->
                                    val selected = answers.getOrNull(index) == choice
                                    OutlinedButton(enabled = enabled, onClick = { answers = ArrayList(answers).apply { set(index, choice) }; confirm = false },
                                        shape = shape, border = BorderStroke(if (selected) 2.dp else 1.dp, if (selected) WeaverTokens.indigo else WeaverTokens.line),
                                        modifier = Modifier.heightIn(min = 48.dp), contentPadding = PaddingValues(horizontal = 16.dp)) { Text(choice) }
                                }
                            }
                            OutlinedTextField(answers.getOrElse(index) { "" }, onValueChange = { value ->
                                answers = ArrayList(answers).apply { set(index, value) }; confirm = false
                            }, enabled = enabled, singleLine = true, label = { Text("직접 답변 ${index + 1}") }, modifier = Modifier.fillMaxWidth())
                        }
                        Surface(color = kindBackground(WeaverTokens.request), shape = shape, border = BorderStroke(1.dp, WeaverTokens.hollow.color)) {
                            Column(Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 10.dp), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                                Text(document.preview.label, style = MaterialTheme.typography.bodySmall, color = WeaverTokens.muted)
                                Text(document.preview.title, style = MaterialTheme.typography.titleSmall)
                                Text(if (editing) body else document.preview.body, style = MaterialTheme.typography.bodyMedium)
                            }
                        }
                    }
                }
                val original: @Composable () -> Unit = {
                    Surface(color = WeaverTokens.bg, shape = shape, border = BorderStroke(1.dp, WeaverTokens.line), modifier = Modifier.testTag("review-source")) {
                        Column {
                            TextButton(onClick = { source = !source }, modifier = Modifier.fillMaxWidth().heightIn(min = 48.dp)) { Text(if (source) "전체 원문 접기" else "전체 원문 보기") }
                            if (source) {
                                p.questions.map { it.sourceExcerpt }.filter { it.isNotBlank() }.distinct().forEach { Text(it, Modifier.padding(12.dp), style = MaterialTheme.typography.bodyMedium) }
                                Text(p.sourceText.ifBlank { "원문이 포함되지 않은 문서입니다" }, Modifier.padding(12.dp), style = MaterialTheme.typography.bodyMedium)
                            }
                        }
                    }
                }
                if (sideBySide) Row(horizontalArrangement = Arrangement.spacedBy(14.dp)) {
                    Box(Modifier.weight(1f)) { questions() }; Box(Modifier.weight(1f)) { original() }
                } else { questions(); original() }
                TextButton(onClick = { editing = !editing }, enabled = enabled) { Text(if (editing) "수정 접기" else "본문·피드백 수정") }
                if (editing) {
                    OutlinedTextField(body, onValueChange = { body = it; confirm = false }, enabled = enabled, label = { Text("요약 본문") }, modifier = Modifier.fillMaxWidth())
                    OutlinedTextField(feedback, onValueChange = { feedback = it; confirm = false }, enabled = enabled, label = { Text("추가 피드백 (선택)") }, modifier = Modifier.fillMaxWidth())
                }
                message?.let { Text(it, style = MaterialTheme.typography.bodySmall) }
                pending?.let { entry ->
                    var expired by remember(entry) { mutableStateOf(false) }
                    LaunchedEffect(entry) { delay((entry.fireAt - System.currentTimeMillis()).coerceAtLeast(0)); expired = true }
                    TextButton(onClick = { onUndo(entry) }, enabled = !expired, modifier = Modifier.testTag("review-undo")) { Text(if (expired) "거절 전송 중" else "거절 예정 · 되돌리기") }
                }
                footer()
            }
            if (confirm && document.risk != null) Surface(color = kindBackground(WeaverTokens.request), border = BorderStroke(1.dp, WeaverTokens.request.color), shape = shape, modifier = Modifier.padding(horizontal = 20.dp).testTag("risk-confirmation")) {
                Column(Modifier.padding(12.dp)) {
                    Text("한 번 더 확인", style = MaterialTheme.typography.titleSmall)
                    Text(document.risk.explanation, style = MaterialTheme.typography.bodyMedium)
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        OutlinedButton(onClick = { confirm = false }, modifier = Modifier.weight(1f)) { Text("취소") }
                        Button(enabled = ready, onClick = { onApprove(ApprovalInput(answers, body, feedback), true) }, modifier = Modifier.weight(1f)) { Text("그래도 승인") }
                    }
                }
            }
            HorizontalDivider(color = WeaverTokens.line)
            Row(Modifier.fillMaxWidth().background(WeaverTokens.surface).padding(horizontal = 20.dp, vertical = 10.dp), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                OutlinedButton(onClick = onReject, enabled = enabled, shape = shape, modifier = Modifier.weight(0.33f).heightIn(min = 48.dp).testTag("review-reject")) { Text("거절") }
                Button(enabled = ready, onClick = {
                    if (document.risk != null) confirm = true else onApprove(ApprovalInput(answers, body, feedback), false)
                }, shape = shape, modifier = Modifier.weight(0.67f).heightIn(min = 48.dp).testTag("review-approve")) { Text(if (body != p.draftBody) "수정 제출" else "승인") }
            }
        }
    }
}

@Suppress("DEPRECATION")
@Composable
private fun WikiText(text: String, vault: String) {
    val handler = LocalUriHandler.current
    val color = MaterialTheme.colorScheme.primary
    val annotated = remember(text, vault, color) {
        buildAnnotatedString {
            var offset = 0
            wikiLinks(text, vault).forEach { link ->
                append(text.substring(offset, link.start))
                val start = length
                append(link.label)
                link.uri?.let { uri ->
                    addStyle(SpanStyle(color = color, textDecoration = TextDecoration.Underline), start, length)
                    addStringAnnotation("wiki", uri, start, length)
                }
                offset = link.end
            }
            append(text.substring(offset))
        }
    }
    ClickableText(annotated, style = MaterialTheme.typography.bodyLarge, onClick = { position ->
        annotated.getStringAnnotations("wiki", position, position).firstOrNull()?.let {
            runCatching { handler.openUri(it.item) }
        }
    })
}
