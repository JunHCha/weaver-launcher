package io.github.junhcha.weaver.ui

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.setValue
import kotlinx.coroutines.CancellationException
import kotlinx.serialization.json.*

/** The sole connection to the shared native approval presenter. No transport credentials cross it. */
interface ApprovalPanelPort {
    suspend fun snapshot(): JsonObject
    suspend fun execute(command: ApprovalCommand): JsonObject
}

data class ApprovalCommand(val type: String, val payload: JsonObject)

/** One host screen generation; retained across renderer recreation, discarded on pairing change. */
class ApprovalBridge(val screenInstanceId: String, private val port: ApprovalPanelPort, private val isCurrent: () -> Boolean = { true }) {
    var contentHeight by mutableIntStateOf(280)
        private set
    private val replies = LinkedHashMap<String, Pair<String, String>>()
    private val requestIds = mutableMapOf<String, String>()
    private val json = Json

    suspend fun receive(raw: String): String {
        var requestId = ""
        fun error(code: String) = response(requestId, false, buildJsonObject { put("code", code) })
        if (raw.length > 16_384) return error("INVALID_MESSAGE")
        val message = runCatching { json.parseToJsonElement(raw).jsonObject }.getOrNull()
            ?: return error("INVALID_MESSAGE")
        requestId = message.string("requestId") ?: return error("INVALID_MESSAGE")
        if (!identifier(requestId)) return error("INVALID_MESSAGE")
        if (message.keys != setOf("bridgeVersion", "requestId", "screenInstanceId", "type", "payload")) return error("INVALID_MESSAGE")
        if (message["bridgeVersion"] != JsonPrimitive(1)) return error("UNSUPPORTED_VERSION")
        if (message.string("screenInstanceId") != screenInstanceId || !isCurrent()) return error("STALE_SCREEN")
        val type = message.string("type") ?: return error("INVALID_MESSAGE")
        val payload = message["payload"] as? JsonObject ?: return error("INVALID_MESSAGE")
        val permitted = when (type) {
            "ready", "getApprovals", "refreshApprovals" -> payload.isEmpty()
            "reportHeight" -> height(payload) != null
            "openReview" -> packageRevision(payload, setOf("packageId", "expectedRevision"))
            "scheduleReject" -> packageRevision(payload, setOf("packageId", "expectedRevision", "commandId")) && identifier(payload.string("commandId"))
            "undoReject" -> packageRevision(payload, setOf("packageId", "expectedRevision", "undoId")) && identifier(payload.string("undoId"))
            "saveUiState" -> payload.keys.all { it in setOf("selectedId", "scrollAnchor", "focusTarget") } && payload.values.all { it is JsonPrimitive && it.isString && it.content.length <= 128 }
            else -> return error("UNSUPPORTED_COMMAND")
        }
        if (!permitted) return error("INVALID_PAYLOAD")
        if (requestIds[requestId]?.let { it != raw } == true) return error("REQUEST_ID_REUSED")
        val cached = type in setOf("scheduleReject", "undoReject", "openReview")
        replies[requestId]?.let { return it.second }
        // Never evict a successful mutation and then replay it in this screen generation.
        if (cached && replies.size >= 512) return error("SCREEN_EXPIRED")
        requestIds[requestId] = raw
        val reply = try {
            val result = when (type) {
                "ready", "getApprovals" -> port.snapshot()
                "reportHeight" -> { contentHeight = height(payload)!!; JsonObject(emptyMap()) }
                else -> port.execute(ApprovalCommand(type, payload))
            }
            response(requestId, true, result)
        } catch (cancel: CancellationException) {
            throw cancel
        } catch (_: Exception) {
            error("COMMAND_FAILED") // No raw exception, body, path, URL or credential in JS.
        }
        if (cached) replies[requestId] = raw to reply
        return reply
    }

    private fun response(id: String, ok: Boolean, data: JsonObject) = buildJsonObject {
        put("bridgeVersion", 1); put("requestId", id); put("screenInstanceId", screenInstanceId)
        put("ok", ok); put(if (ok) "payload" else "error", data)
    }.toString()

    private fun height(payload: JsonObject): Int? {
        if (payload.keys != setOf("height")) return null
        val value = (payload["height"] as? JsonPrimitive)?.takeUnless { it.isString }?.doubleOrNull ?: return null
        if (!value.isFinite() || value <= 0 || value > 20000) return null
        return kotlin.math.round(value).toInt().coerceAtLeast(1)
    }

    private fun packageRevision(p: JsonObject, keys: Set<String>) = p.keys == keys &&
        identifier(p.string("packageId")) && (p["expectedRevision"] as? JsonPrimitive)?.let { !it.isString && (it.longOrNull ?: -1) >= 0 } == true

    private fun identifier(s: String?) = s != null && s.length in 1..128 && s.all { it.isLetterOrDigit() || it in "-_: ." } && '\n' !in s
}

private fun JsonObject.string(key: String): String? = (get(key) as? JsonPrimitive)?.takeIf { it.isString }?.content
