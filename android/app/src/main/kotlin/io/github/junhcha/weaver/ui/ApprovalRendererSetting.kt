package io.github.junhcha.weaver.ui

import android.content.Context
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.platform.LocalContext
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

internal object ApprovalRendererPreference {
    private fun preferences(context: Context) = context.getSharedPreferences("approval-renderer", Context.MODE_PRIVATE)
    fun read(context: Context): Boolean = preferences(context).getBoolean("web", false)
    fun write(context: Context, web: Boolean): Boolean = preferences(context).edit().putBoolean("web", web).commit()
}

/** Debug-only preference for comparing approval panel implementations. */
@Composable
internal fun ApprovalRendererSetting() {
    val context = LocalContext.current.applicationContext
    val scope = rememberCoroutineScope()
    var web by remember { mutableStateOf(false) }
    var busy by remember { mutableStateOf(true) }
    var error by remember { mutableStateOf(false) }
    LaunchedEffect(context) {
        web = withContext(Dispatchers.IO) { runCatching { ApprovalRendererPreference.read(context) }.getOrDefault(false) }
        busy = false
    }
    OutlinedButton(enabled = !busy, onClick = {
        busy = true
        scope.launch {
            val next = !web
            val saved = withContext(Dispatchers.IO) { runCatching { ApprovalRendererPreference.write(context, next) }.getOrDefault(false) }
            if (saved) web = next
            error = !saved
            busy = false
        }
    }) { Text(if (web) "승인 패널: WebView → Compose" else "승인 패널: Compose → WebView") }
    if (error) Text("승인 패널 설정을 저장하지 못했어요")
}
