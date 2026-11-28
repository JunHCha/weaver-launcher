package io.github.junhcha.weaver.ui

import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import io.github.junhcha.weaver.BuildConfig
import kotlinx.serialization.json.JsonObject

/** Installed by the shared approval presenter owner; absent while that integration is unavailable. */
data class ApprovalPanelConnection(val bridge: ApprovalBridge, val snapshot: JsonObject?)
val LocalApprovalPanelConnection = staticCompositionLocalOf<ApprovalPanelConnection?> { null }

@Composable
internal fun ApprovalRenderer(fallback: @Composable () -> Unit) {
    val connection = LocalApprovalPanelConnection.current
    var web by rememberSaveable { mutableStateOf(false) }
    var failed by remember(connection) { mutableStateOf(false) }
    Column {
        if (BuildConfig.DEBUG) TextButton(onClick = { web = !web; failed = false }) {
            Text(if (web) "승인 패널: WebView → Compose" else "승인 패널: Compose → WebView")
        }
        if (BuildConfig.DEBUG && web && connection != null && !failed) {
            ApprovalWebView(connection.bridge, connection.snapshot, Modifier.fillMaxWidth().height(280.dp), onFailure = { failed = true })
        } else {
            if (BuildConfig.DEBUG && web) Text(if (failed) "WebView를 사용할 수 없어 Compose로 표시합니다" else "공용 승인 패널 연결 준비 중 · Compose로 표시합니다")
            fallback()
        }
    }
}
