package io.github.junhcha.weaver.ui

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.defaultMinSize
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.produceState
import androidx.compose.ui.platform.LocalContext
import io.github.junhcha.weaver.transport.TransportSettings
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import io.github.junhcha.weaver.phone.Direction
import io.github.junhcha.weaver.phone.PhoneThread
import io.github.junhcha.weaver.phone.DueKind
import io.github.junhcha.weaver.phone.NowEntry
import io.github.junhcha.weaver.phone.NowView
import io.github.junhcha.weaver.phone.SeoulZone
import io.github.junhcha.weaver.phone.StatusCounts
import java.time.Instant

/** "지금": only what needs deciding today. The status strip only reports counts. */
@Composable
internal fun NowScreen(
    view: NowView?,
    counts: StatusCounts,
    now: Instant,
    connected: Boolean,
    onOpenSettings: () -> Unit,
    zone: java.time.ZoneId = SeoulZone,
    onThread: (PhoneThread) -> Unit = {},
    handling: (@Composable () -> Unit)? = null,
    onReview: (String) -> Unit = {},
    counterparts: Map<String, String> = emptyMap(),
    /** Server results (tasks and cards) in place of the Thread based sections; null keeps those. */
    results: (@Composable () -> Unit)? = null,
    approvalContent: (@Composable () -> Unit)? = null,
    lastSyncAt: Long? = null,
    changesContent: (@Composable () -> Unit)? = null,
) {
    val localNow = now.atZone(zone)
    val today = localNow.toLocalDate()
    val context = LocalContext.current.applicationContext
    val syncAt by produceState<Long?>(lastSyncAt, context, now, lastSyncAt) {
        if (lastSyncAt == null) value = withContext(Dispatchers.IO) { TransportSettings.of(context).lastSyncAt }
    }
    Column(Modifier.fillMaxSize().background(WeaverTokens.bg).testTag("now-screen")) {
        Row(Modifier.fillMaxWidth().padding(start = 16.dp, end = 4.dp, top = 0.dp), verticalAlignment = Alignment.CenterVertically) {
            Text("지금", style = MaterialTheme.typography.titleLarge.copy(fontSize = 17.sp), color = WeaverTokens.ink)
            Muted("${today.monthValue}월 ${today.dayOfMonth}일 ${today.dayOfWeekKo()} · %02d:%02d".format(localNow.hour, localNow.minute), Modifier.weight(1f).padding(start = 8.dp))
            TextButton(onClick = onOpenSettings, Modifier.defaultMinSize(minHeight = 48.dp)) { Text("수집·설정") }
        }
        StatusStrip(counts, syncAt, zone)
        handling?.invoke()
        Column(
            Modifier.weight(1f).verticalScroll(rememberScrollState()).padding(start = 16.dp, end = 16.dp, bottom = 4.dp),
            verticalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            if (approvalContent != null) approvalContent() else ApprovalSection(onReview, counterparts, zone)
            changesContent?.invoke()
            when {
                results != null -> results()
                view == null -> Muted("불러오는 중")
                view.isEmpty -> Muted(if (connected) "지금 처리할 일이 없어요" else "연결된 데이터 없음")
                else -> {
                    NowSection("기한 지남", view.overdue, emphasis = true, onThread = onThread) { entry ->
                        "마감 ${entry.thread.deadline?.shortDate()} · ${entry.thread.typeLabel()} · ${entry.thread.counterpart.orEmpty()}"
                    }
                    NowSection("오늘", view.today, onThread = onThread) { entry ->
                        val time = if (entry.dueKind == DueKind.SCHEDULE) entry.thread.scheduleAt?.atZone(zone)?.toLocalTime()?.let { "%02d:%02d".format(it.hour, it.minute) } else "마감 오늘"
                        listOfNotNull(time, entry.thread.typeLabel(), entry.thread.tags.firstOrNull().takeIf { entry.dueKind == DueKind.SCHEDULE } ?: entry.thread.counterpart)
                            .joinToString(" · ")
                    }
                    NowSection("새로 반영됨", view.recent, onThread = onThread) { entry ->
                        val occurred = entry.thread.occurredAt.atZone(zone)
                        val recordedDay = entry.thread.recordedAt.atZone(zone).toLocalDate()
                        val occurredDay = occurred.toLocalDate()
                        val seoulToday = now.atZone(zone).toLocalDate()
                        val day = when (occurredDay) {
                            seoulToday -> "오늘"
                            seoulToday.minusDays(1) -> "어제"
                            else -> occurredDay.shortDate()
                        }
                        val reflected = if (occurredDay != recordedDay) " · ${recordedDay.shortDate()} 반영" else ""
                        "$day ${"%02d:%02d".format(occurred.hour, occurred.minute)} · ${entry.thread.kind.label} · ${entry.thread.source}$reflected${if (entry.revised) " · 변경 반영" else ""}"
                    }
                }
            }
        }
    }
}

@Composable
private fun StatusStrip(counts: StatusCounts, syncAt: Long?, zone: java.time.ZoneId) {
    Row(
        Modifier.fillMaxWidth().testTag("status-strip").padding(horizontal = 16.dp),
        horizontalArrangement = Arrangement.spacedBy(6.dp),
    ) {
        StatusCell("처리 중", counts.processing)
        StatusCell("정지", counts.stopped)
        val sync = syncAt?.takeIf { it > 0 }?.let { Instant.ofEpochMilli(it).atZone(zone) }
        val label = sync?.let { "마지막 동기화 %02d:%02d".format(it.hour, it.minute) } ?: "마지막 동기화 없음"
        StatusCell(label)
    }
}

@Composable
private fun StatusCell(label: String, count: Int? = null) {
    Surface(
        shape = RoundedCornerShape(999.dp),
        color = WeaverTokens.surface, border = BorderStroke(1.dp, WeaverTokens.line),
    ) {
        Row(Modifier.padding(horizontal = 8.dp, vertical = 4.dp), verticalAlignment = Alignment.CenterVertically) {
            Text(label, style = MaterialTheme.typography.labelMedium, color = WeaverTokens.muted)
            count?.let { Text(" $it", style = MaterialTheme.typography.labelMedium, color = WeaverTokens.muted) }
        }
    }
}

@Composable
private fun NowSection(title: String, entries: List<NowEntry>, emphasis: Boolean = false, onThread: (PhoneThread) -> Unit, detail: (NowEntry) -> String) {
    if (entries.isEmpty()) return
    SectionHeading(title, emphasis)
    entries.forEach { entry ->
        val badge = when {
            entry.thread.retracted == true -> "철회됨"
            entry.thread.kind == io.github.junhcha.weaver.phone.ThreadKind.REQUEST && entry.thread.open == false -> "해결됨"
            entry.thread.revision > entry.thread.seq -> "새 변경"
            else -> null
        }
        ThreadCard(entry.thread, detail(entry), badge = badge, onClick = { onThread(entry.thread) })
    }
}

/** "받은 요청" / "보낸 요청" when the direction is known, otherwise the plain kind. */
private fun PhoneThread.typeLabel(): String = when (direction) {
    Direction.RECEIVED -> "받은 요청"
    Direction.SENT -> "보낸 요청"
    null -> kind.label
}
