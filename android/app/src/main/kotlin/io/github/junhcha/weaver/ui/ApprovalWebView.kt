package io.github.junhcha.weaver.ui

import android.annotation.SuppressLint
import android.net.Uri
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebSettings
import android.webkit.WebViewClient
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.viewinterop.AndroidView
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.webkit.WebViewAssetLoader
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import java.io.ByteArrayInputStream
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put

internal const val ApprovalOrigin = "https://appassets.androidplatform.net"
internal const val ApprovalPage = "$ApprovalOrigin/assets/approvals/index.html"

internal fun approvalAssetAllowed(uri: Uri): Boolean = uri.scheme == "https" &&
    uri.authority == "appassets.androidplatform.net" && uri.encodedPath in setOf(
        "/assets/approvals/index.html", "/assets/approvals/panel.css", "/assets/approvals/panel.js",
    ) || (uri.scheme == "https" && uri.authority == "appassets.androidplatform.net" &&
        Regex("/assets/approvals/fonts/ibm-plex-sans-kr-[a-z0-9-]+\\.woff2").matches(uri.encodedPath.orEmpty()))

/** Unsupported/crashed renderers immediately return to the caller's Compose fallback. */
@SuppressLint("SetJavaScriptEnabled")
@Composable
fun ApprovalWebView(bridge: ApprovalBridge, snapshot: JsonObject?, modifier: Modifier = Modifier, onFailure: () -> Unit) {
    val scope = rememberCoroutineScope()
    val mutex = remember(bridge) { Mutex() }
    val failure by rememberUpdatedState(onFailure)
    val lifecycle = LocalLifecycleOwner.current.lifecycle
    var view by remember { mutableStateOf<WebView?>(null) }
    var loaded by remember { mutableStateOf(false) }
    DisposableEffect(lifecycle, view) {
        val observer = LifecycleEventObserver { _, event ->
            if (event == Lifecycle.Event.ON_RESUME) view?.onResume()
            if (event == Lifecycle.Event.ON_PAUSE) view?.onPause()
        }
        lifecycle.addObserver(observer)
        onDispose { lifecycle.removeObserver(observer) }
    }
    LaunchedEffect(snapshot, loaded) {
        if (loaded && snapshot != null) {
            val event = buildJsonObject { put("type", "approvalsChanged"); put("payload", snapshot) }
            view?.evaluateJavascript("window.approvalPanel.receive(${JsonPrimitive(event.toString())});", null)
        }
    }
    AndroidView(modifier = modifier, factory = { context ->
        WebView(context).apply {
            view = this
            configureApprovalWebSettings(settings)
            isVerticalScrollBarEnabled = false
            isHorizontalScrollBarEnabled = false
            overScrollMode = WebView.OVER_SCROLL_NEVER
            val loader = WebViewAssetLoader.Builder()
                .addPathHandler("/assets/", WebViewAssetLoader.AssetsPathHandler(context)).build()
            webViewClient = object : WebViewClient() {
                override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest) = true
                @Deprecated("Deprecated in Java")
                override fun shouldOverrideUrlLoading(view: WebView, url: String) = true
                override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse =
                    if (approvalAssetAllowed(request.url)) loader.shouldInterceptRequest(request.url) ?: denied() else denied()
                override fun onPageFinished(view: WebView, url: String) { loaded = true }
                override fun onReceivedError(view: WebView, request: WebResourceRequest, error: android.webkit.WebResourceError) {
                    if (request.isForMainFrame) failure()
                }
                override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean {
                    failure()
                    return true
                }
            }
            if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
                WebViewCompat.addWebMessageListener(this, "ApprovalNative", setOf(ApprovalOrigin)) { _, message, origin, mainFrame, reply ->
                    if (mainFrame && origin.toString() == ApprovalOrigin) {
                        val raw = message.data ?: ""
                        scope.launch { mutex.withLock { reply.postMessage(bridge.receive(raw)) } }
                    }
                }
                loadUrl("$ApprovalPage#${Uri.encode(bridge.screenInstanceId)}")
            } else post { failure() }
        }
    }, onRelease = { webView ->
        view = null
        webView.stopLoading()
        webView.destroy()
    })
}

private fun denied() = WebResourceResponse("text/plain", "UTF-8", 403, "Blocked", emptyMap(), ByteArrayInputStream(byteArrayOf()))

@Suppress("DEPRECATION")
internal fun configureApprovalWebSettings(settings: WebSettings) = settings.apply {
    javaScriptEnabled = true
    allowFileAccess = false
    allowContentAccess = false
    allowFileAccessFromFileURLs = false
    allowUniversalAccessFromFileURLs = false
    blockNetworkLoads = true
    domStorageEnabled = false
    mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
    javaScriptCanOpenWindowsAutomatically = false
    setSupportMultipleWindows(false)
}
