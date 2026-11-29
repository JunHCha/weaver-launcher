package io.github.junhcha.weaver.ui

import io.github.junhcha.weaver.approval.ApprovalAdapter
import java.time.ZoneId
import kotlinx.serialization.json.*

/** Repository access and revision checks stay inside the shared native adapter. */
internal class ApprovalAdapterPort(
    private val adapter: ApprovalAdapter,
    private val counterparts: Map<String, String>,
    private val zone: ZoneId,
    private val generation: String,
    private val openReview: (String) -> Unit,
    private val changed: () -> Unit,
    private val readUiState: () -> JsonObject = { JsonObject(emptyMap()) },
    private val saveUiState: (JsonObject) -> Unit = {},
) : ApprovalPanelPort {
    private var version = 0L
    override suspend fun snapshot(): JsonObject {
        val rows = adapter.snapshot(counterparts, zone).rows
        return buildJsonObject {
            put("stateVersion", ++version); put("generation", generation); put("uiState", readUiState())
            putJsonArray("rows") { rows.forEach { row -> add(buildJsonObject {
                put("packageId", row.packageId); put("revision", row.revision)
                put("title", row.title); put("meta", row.meta); put("badge", row.badge); put("readable", row.readable)
                row.pendingReject?.let { pending -> putJsonObject("pendingReject") {
                    put("undoId", pending.fireAt.toString()); put("fireAt", pending.fireAt)
                } }
            }) } }
        }
    }
    override suspend fun execute(command: ApprovalCommand): JsonObject {
        val p = command.payload
        val id = p["packageId"]?.jsonPrimitive?.content
        val revision = p["expectedRevision"]?.jsonPrimitive?.longOrNull
        when (command.type) {
            "openReview" -> { adapter.getReview(requireNotNull(id), requireNotNull(revision)); openReview(id) }
            "scheduleReject" -> { adapter.scheduleReject(requireNotNull(id), requireNotNull(revision)); changed() }
            "undoReject" -> {
                val entry = adapter.snapshot(counterparts, zone).rows.firstOrNull {
                    it.packageId == id && it.revision == revision && it.pendingReject?.fireAt?.toString() == p["undoId"]?.jsonPrimitive?.content
                }?.pendingReject ?: error("stale undo")
                check(adapter.undoReject(entry)); changed()
            }
            "refreshApprovals" -> { adapter.refresh(); changed() }
            "saveUiState" -> saveUiState(p)
            else -> error("unsupported")
        }
        return buildJsonObject { put("accepted", true) }
    }
}
