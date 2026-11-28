package io.github.junhcha.weaver.ui

import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import io.github.junhcha.weaver.BuildConfig
import io.github.junhcha.weaver.approval.ApprovalAdapter
import java.time.ZoneId
import java.util.UUID
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonObject

@Composable
internal fun ApprovalRenderer(onReview: (String) -> Unit, counterparts: Map<String, String>, zone: ZoneId, fallback: @Composable () -> Unit) {
    var web by rememberSaveable { mutableStateOf(false) }
    var failed by remember { mutableStateOf(false) }
    val context = LocalContext.current.applicationContext
    val adapter = remember(context) { ApprovalAdapter(context) }
    val changes by adapter.changes.collectAsState()
    val currentReview by rememberUpdatedState(onReview)
    var refresh by remember { mutableIntStateOf(0) }
    val generation = remember { UUID.randomUUID().toString() }
    val port = remember(adapter, counterparts, zone, generation) {
        ApprovalAdapterPort(adapter, counterparts, zone, generation, { currentReview(it) }, { refresh++ })
    }
    val bridge = remember(port) { ApprovalBridge(generation, port) }
    var snapshot by remember(port) { mutableStateOf<JsonObject?>(null) }
    LaunchedEffect(port, changes, refresh, web) {
        if (web) runCatching { port.snapshot() }.onSuccess { snapshot = it }.onFailure { failed = true }
    }
    LaunchedEffect(port, changes, refresh, web) {
        if (web) runCatching { adapter.snapshot(counterparts, zone).rows.mapNotNull { it.pendingReject } }
            .getOrDefault(emptyList()).forEach { pending -> launch {
                delay((pending.fireAt - System.currentTimeMillis()).coerceAtLeast(0))
                runCatching { adapter.flushDueRejects(maxOf(System.currentTimeMillis(), pending.fireAt)) }
                refresh++
            } }
    }
    Column {
        if (BuildConfig.DEBUG) TextButton(onClick = { web = !web; failed = false }) {
            Text(if (web) "승인 패널: WebView → Compose" else "승인 패널: Compose → WebView")
        }
        if (BuildConfig.DEBUG && web && !failed) {
            ApprovalWebView(bridge, snapshot, Modifier.fillMaxWidth().height(280.dp), onFailure = { failed = true })
        } else {
            if (BuildConfig.DEBUG && web && failed) Text("WebView를 사용할 수 없어 Compose로 표시합니다")
            fallback()
        }
    }
}
