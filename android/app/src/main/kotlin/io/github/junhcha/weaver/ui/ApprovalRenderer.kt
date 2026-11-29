package io.github.junhcha.weaver.ui

import android.content.SharedPreferences
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.material3.Text
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import io.github.junhcha.weaver.BuildConfig
import io.github.junhcha.weaver.approval.ApprovalAdapter
import java.time.ZoneId
import java.util.UUID
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.Json

@Composable
internal fun ApprovalRenderer(onReview: (String) -> Unit, counterparts: Map<String, String>, zone: ZoneId, webContent: @Composable (ApprovalBridge, JsonObject?, () -> Unit) -> Unit = { bridge, snapshot, onFailure ->
    ApprovalWebView(bridge, snapshot, Modifier.fillMaxWidth().height(bridge.contentHeight.dp), onFailure)
}, fallback: @Composable () -> Unit) {
    var web by remember { mutableStateOf(false) }
    val context = LocalContext.current.applicationContext
    LaunchedEffect(context) {
        web = BuildConfig.DEBUG && withContext(Dispatchers.IO) {
            runCatching { ApprovalRendererPreference.read(context) }.getOrDefault(false)
        }
    }
    var failed by remember { mutableStateOf(false) }
    val adapter = remember(context) { ApprovalAdapter(context) }
    val changes by adapter.changes.collectAsState()
    val currentReview by rememberUpdatedState(onReview)
    var refresh by remember { mutableIntStateOf(0) }
    val transportPrefs = remember(context) { context.getSharedPreferences("transport", android.content.Context.MODE_PRIVATE) }
    val courierPrefs = remember(context) { context.getSharedPreferences("courier", android.content.Context.MODE_PRIVATE) }
    var pairingEpoch by remember { mutableIntStateOf(0) }
    DisposableEffect(transportPrefs, courierPrefs) {
        val listener = SharedPreferences.OnSharedPreferenceChangeListener { _, key ->
            if (key in setOf("token", "server_id", "device_id", "url", "tree")) pairingEpoch++
        }
        transportPrefs.registerOnSharedPreferenceChangeListener(listener)
        courierPrefs.registerOnSharedPreferenceChangeListener(listener)
        onDispose { transportPrefs.unregisterOnSharedPreferenceChangeListener(listener); courierPrefs.unregisterOnSharedPreferenceChangeListener(listener) }
    }
    val pairingStamp = remember(pairingEpoch) { approvalPairingStamp(transportPrefs, courierPrefs) }
    val generation = remember(pairingEpoch) { UUID.randomUUID().toString() }
    var uiState by rememberSaveable(pairingEpoch) { mutableStateOf("{}") }
    val port = remember(adapter, counterparts, zone, generation) {
        ApprovalAdapterPort(adapter, counterparts, zone, generation, { currentReview(it) }, { refresh++ },
            { runCatching { Json.parseToJsonElement(uiState) as JsonObject }.getOrDefault(JsonObject(emptyMap())) },
            { uiState = it.toString() })
    }
    val bridge = remember(port) { ApprovalBridge(generation, port) {
        pairingStamp == approvalPairingStamp(transportPrefs, courierPrefs)
    } }
    var snapshot by remember(port) { mutableStateOf<JsonObject?>(null) }
    LaunchedEffect(port, changes, refresh, web) {
        if (web) runCatching { port.snapshot() }.onFailure { if (it is CancellationException) throw it }.onSuccess { snapshot = it }.onFailure { failed = true }
    }
    LaunchedEffect(port, changes, refresh, web) {
        if (web) runCatching { adapter.snapshot(counterparts, zone).rows.mapNotNull { it.pendingReject } }
            .onFailure { if (it is CancellationException) throw it }.getOrDefault(emptyList()).forEach { pending -> launch {
                delay((pending.fireAt - System.currentTimeMillis()).coerceAtLeast(0))
                runCatching { adapter.flushDueRejects(maxOf(System.currentTimeMillis(), pending.fireAt)) }
                    .onFailure { if (it is CancellationException) throw it }
                refresh++
            } }
    }
    Column {
        if (BuildConfig.DEBUG && web && !failed) {
            key(bridge) {
                webContent(bridge, snapshot) { failed = true }
            }
        } else {
            if (BuildConfig.DEBUG && web && failed) Text("WebView를 사용할 수 없어 Compose로 표시합니다")
            fallback()
        }
    }
}

internal fun approvalPairingStamp(transport: SharedPreferences, courier: SharedPreferences): List<String?> =
    listOf(transport.getString("token", null), transport.getString("server_id", null),
        transport.getString("device_id", null), transport.getString("url", null), courier.getString("tree", null))
