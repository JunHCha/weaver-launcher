package io.github.junhcha.weaver.ui

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.defaultMinSize
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Surface
import androidx.compose.ui.Alignment
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import io.github.junhcha.weaver.inbox.InboxDatabase
import io.github.junhcha.weaver.inbox.InboxRuntime
import io.github.junhcha.weaver.phone.PhoneThread
import io.github.junhcha.weaver.phone.WikiPage
import java.time.Instant
import java.time.OffsetDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

internal data class ChangeAlertGroup(val items: List<InboxDatabase.AlertItem>, val latestAt: Instant) {
    val latest get() = items.first { alertInstant(it) == latestAt }
}

private fun alertInstant(alert: InboxDatabase.AlertItem): Instant? =
    runCatching { OffsetDateTime.parse(alert.lastAt ?: alert.createdAt).toInstant() }.getOrNull()

/** An alert with an unreadable time is skipped, so one bad row cannot take down the now tab. */
internal fun groupChangeAlerts(alerts: List<InboxDatabase.AlertItem>): List<ChangeAlertGroup> =
    alerts.filter { alertInstant(it) != null }
        .groupBy { listOf(it.serverId, it.packageId, it.threadId, it.message) }
        .values.map { items -> ChangeAlertGroup(items, items.maxOf { alertInstant(it)!! }) }.sortedByDescending { it.latestAt }

/** Changes stay visible until the user explicitly acknowledges every alert in the group. */
@Composable
internal fun ChangeAlertsSection(loaded: Boolean, pages: List<WikiPage>, threads: List<PhoneThread>, onDocument: (String) -> Unit, onThread: (String) -> Unit) {
    if (!loaded) return // pages are still loading: a missing page now would be mistaken for a deleted one
    val context = LocalContext.current.applicationContext
    val scope = rememberCoroutineScope()
    val version by InboxRuntime.changes.collectAsState()
    var alerts by remember { mutableStateOf(emptyList<InboxDatabase.AlertItem>()) }
    LaunchedEffect(version) {
        alerts = withContext(Dispatchers.IO) { runCatching { InboxRuntime.alerts(context) }.getOrDefault(emptyList()) }
    }
    ChangeAlertsContent(groupChangeAlerts(alerts), pages, threads, onDocument, onThread) { group ->
        scope.launch(Dispatchers.IO) {
            InboxRuntime.dismissAlerts(context, group.items)
        }
    }
}

@Composable
internal fun ChangeAlertsContent(groups: List<ChangeAlertGroup>, pages: List<WikiPage>, threads: List<PhoneThread>,
    onDocument: (String) -> Unit, onThread: (String) -> Unit, onConfirm: (ChangeAlertGroup) -> Unit) {
    if (groups.isEmpty()) return
    Column(Modifier.fillMaxWidth().testTag("change-alerts"), verticalArrangement = Arrangement.spacedBy(6.dp)) {
        Text("확인할 변경 ${groups.size}", Modifier.padding(top = 14.dp), style = MaterialTheme.typography.titleSmall, color = WeaverTokens.indigo)
        groups.forEach { group ->
            val alert = group.latest
            val document = InboxRuntime.wikiDocument(alert.packageId)
            val page = pages.firstOrNull { it.id == document }
            val thread = if (document == null) threads.firstOrNull { it.id == alert.threadId } else null
            val open: (() -> Unit)? = when {
                document != null -> if (page != null) ({ onDocument(document) }) else null
                thread != null -> ({ onThread(thread.id) })
                else -> null
            }
            val time = group.latestAt.atZone(ZoneId.systemDefault()).format(DateTimeFormatter.ofPattern("M월 d일 HH:mm"))
            val count = group.items.sumOf { it.occurrences }
            val when_ = if (count > 1) "$time · ${count}회" else time
            Surface(Modifier.fillMaxWidth(), color = WeaverTokens.surface, shape = RoundedCornerShape(WeaverTokens.number("radius.row").dp),
                border = BorderStroke(1.dp, WeaverTokens.line)) {
                Row(Modifier.fillMaxWidth().drawBehind { drawRect(WeaverTokens.indigo, size = Size(WeaverTokens.number("layout.kindBand").dp.toPx(), size.height)) },
                    verticalAlignment = Alignment.CenterVertically) {
                    Column(Modifier.weight(1f).defaultMinSize(minHeight = 48.dp)
                        .then(if (open != null) Modifier.clickable(role = Role.Button, onClick = open) else Modifier)
                        .padding(start = 15.dp, end = 8.dp, top = 9.dp, bottom = 9.dp), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                        when {
                            page != null -> {
                                Text(alert.subjectTitle ?: page.title, style = MaterialTheme.typography.titleSmall, maxLines = 1, overflow = TextOverflow.Ellipsis)
                                Text(if (alert.threadId == "wiki-overwrite") "직접 수정한 내용이 되돌려졌어요. 고칠 내용은 피드백으로 보내 주세요." else "문서가 바뀌었어요. 내용을 확인해 주세요.", style = MaterialTheme.typography.bodySmall)
                            }
                            thread != null -> {
                                Text(alert.subjectTitle ?: thread.content, style = MaterialTheme.typography.titleSmall, maxLines = 1, overflow = TextOverflow.Ellipsis)
                                val at = thread.scheduleAt?.atZone(ZoneId.systemDefault())?.format(DateTimeFormatter.ofPattern("M월 d일 HH:mm"))
                                Text(if (at != null) "일정이 $at(으)로 바뀌었어요. 일정을 확인해 주세요." else "일정이 바뀌었어요. 일정을 확인해 주세요.", style = MaterialTheme.typography.bodySmall)
                            }
                            document != null -> {
                                Text(alert.subjectTitle ?: "확인할 문서", style = MaterialTheme.typography.titleSmall, maxLines = 1, overflow = TextOverflow.Ellipsis)
                                Text("삭제되었거나 아직 불러오지 못한 문서의 변경이에요. 확인하면 사라져요", style = MaterialTheme.typography.bodySmall)
                            }
                            else -> Text(alert.message, style = MaterialTheme.typography.bodySmall, maxLines = 1, overflow = TextOverflow.Ellipsis)
                        }
                        Text(when_, style = MaterialTheme.typography.labelSmall, color = WeaverTokens.muted)
                    }
                    TextButton(onClick = { onConfirm(group) }, Modifier.defaultMinSize(minHeight = 48.dp)) { Text("확인") }
                }
            }
        }
    }
}
