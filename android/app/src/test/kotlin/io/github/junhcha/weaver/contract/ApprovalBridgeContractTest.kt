package io.github.junhcha.weaver.contract

import io.github.junhcha.weaver.ui.ApprovalBridge
import io.github.junhcha.weaver.ui.ApprovalCommand
import io.github.junhcha.weaver.ui.ApprovalPanelPort
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.*
import org.junit.Assert.*
import org.junit.Test

/** Only panel commands cross the bridge. Replies correlate to requests and never expose native errors;
 * screen generations and request identities prevent stale or repeated actions. Text remains JSON data.
 */
class ApprovalBridgeContractTest {
    private val commands = mutableListOf<ApprovalCommand>()
    private var broken = false
    private val bridge = ApprovalBridge("screen-1", object : ApprovalPanelPort {
        override suspend fun snapshot() = buildJsonObject { put("title", "<script>secret & \"text\"</script>") }
        override suspend fun execute(command: ApprovalCommand): JsonObject {
            if (broken) error("token=must-never-reach-js")
            commands += command
            return buildJsonObject { put("accepted", true) }
        }
    })
    private fun message(type: String, payload: JsonObject = buildJsonObject {}, id: String = "r1", screen: String = "screen-1", version: Int = 1) = buildJsonObject {
        put("bridgeVersion", version); put("requestId", id); put("screenInstanceId", screen); put("type", type); put("payload", payload)
    }.toString()
    private fun target(revision: JsonElement = JsonPrimitive(2)) = buildJsonObject { put("packageId", "p1"); put("expectedRevision", revision) }
    private fun receive(raw: String) = runBlocking { Json.parseToJsonElement(bridge.receive(raw)).jsonObject }
    private fun assertCode(expected: String, raw: String) {
        val reply = receive(raw)
        assertEquals(false, reply["ok"]!!.jsonPrimitive.boolean)
        assertEquals(expected, reply["error"]!!.jsonObject["code"]!!.jsonPrimitive.content)
        assertTrue(commands.isEmpty())
    }
    @Test fun snapshot_preserves_original_text_as_json_data_and_correlates_reply() {
        val reply = receive(message("ready"))
        assertEquals("r1", reply["requestId"]!!.jsonPrimitive.content)
        assertEquals("screen-1", reply["screenInstanceId"]!!.jsonPrimitive.content)
        assertEquals("<script>secret & \"text\"</script>", reply["payload"]!!.jsonObject["title"]!!.jsonPrimitive.content)
    }
    @Test fun unknown_command_has_a_fixed_error_without_reaching_native() = assertCode("UNSUPPORTED_COMMAND", message("readFile"))
    @Test fun stale_screen_cannot_issue_a_command() = assertCode("STALE_SCREEN", message("openReview",target(),screen="previous"))
    @Test fun incompatible_bundle_is_rejected() = assertCode("UNSUPPORTED_VERSION", message("ready",version=2))
    @Test fun string_revision_is_not_a_native_revision() = assertCode("INVALID_PAYLOAD", message("openReview",target(JsonPrimitive("2"))))
    @Test fun extra_arguments_cannot_smuggle_an_endpoint() = assertCode("INVALID_PAYLOAD", message("refreshApprovals",buildJsonObject { put("url", "https://example.com") }))
    @Test fun oversized_message_is_rejected_before_parsing() = assertCode("INVALID_MESSAGE", "x".repeat(16_385))
    @Test fun malformed_message_is_a_response_not_an_exception() = assertCode("INVALID_MESSAGE", "[]")
    @Test fun reject_requires_a_command_identity() = assertCode("INVALID_PAYLOAD", message("scheduleReject",target()))
    @Test fun undo_requires_its_durable_undo_identity() = assertCode("INVALID_PAYLOAD", message("undoReject",target()))
    @Test fun repeating_an_identical_command_returns_the_original_reply() {
        val raw = message("openReview",target())
        assertEquals(receive(raw), receive(raw))
        assertEquals(listOf(ApprovalCommand("openReview",target())),commands)
    }
    @Test fun reused_request_identity_cannot_change_the_command() {
        receive(message("openReview",target()))
        val reply = receive(message("refreshApprovals"))
        assertEquals("REQUEST_ID_REUSED",reply["error"]!!.jsonObject["code"]!!.jsonPrimitive.content)
        assertEquals(1,commands.size)
    }
    @Test fun native_failure_does_not_leak_exception_details() {
        broken = true
        val reply = receive(message("openReview",target()))
        assertEquals("COMMAND_FAILED",reply["error"]!!.jsonObject["code"]!!.jsonPrimitive.content)
        assertFalse(reply.toString().contains("token"))
    }
    @Test fun cancellation_propagates_and_does_not_cache_a_failure_reply() = runBlocking {
        var cancelled = true
        val cancellable = ApprovalBridge("screen-1", object : ApprovalPanelPort {
            override suspend fun snapshot(): JsonObject {
                if (cancelled) throw CancellationException("cancelled")
                return buildJsonObject { put("ready", true) }
            }
            override suspend fun execute(command: ApprovalCommand) = buildJsonObject {}
        })
        val raw = message("ready")
        try {
            cancellable.receive(raw)
            fail("Cancellation must propagate")
        } catch (_: CancellationException) { }
        cancelled = false
        assertTrue(Json.parseToJsonElement(cancellable.receive(raw)).jsonObject.getValue("ok").jsonPrimitive.boolean)
    }

    @Test fun repeated_ui_state_saves_do_not_exhaust_mutation_capacity() {
        repeat(513) { index ->
            val reply = receive(message("saveUiState", buildJsonObject { put("scrollAnchor", index.toString()) }, id = "state-$index"))
            assertTrue(reply.getValue("ok").jsonPrimitive.boolean)
        }
        val reject = buildJsonObject { put("packageId", "p1"); put("expectedRevision", 2); put("commandId", "reject-1") }
        assertTrue(receive(message("scheduleReject", reject, id = "reject" )).getValue("ok").jsonPrimitive.boolean)
    }
    @Test fun non_cached_request_ids_cannot_be_reused_for_different_commands() {
        receive(message("saveUiState", buildJsonObject { put("scrollAnchor", "5") }))
        val reply = receive(message("refreshApprovals"))
        assertEquals("REQUEST_ID_REUSED", reply.getValue("error").jsonObject.getValue("code").jsonPrimitive.content)
    }
    private fun height(value: JsonElement) = buildJsonObject { put("height", value) }
    @Test fun panel_height_is_rounded_to_dp() {
        assertTrue(receive(message("reportHeight", height(JsonPrimitive(321.6)))).getValue("ok").jsonPrimitive.boolean)
        assertEquals(322, bridge.contentHeight)
    }
    @Test fun negative_height_is_rejected() = assertCode("INVALID_PAYLOAD", message("reportHeight", height(JsonPrimitive(-1))))
    @Test fun nan_height_is_rejected() = assertCode("INVALID_PAYLOAD", message("reportHeight", height(JsonPrimitive(Double.NaN))))
    @Test fun string_height_is_rejected() = assertCode("INVALID_PAYLOAD", message("reportHeight", height(JsonPrimitive("100"))))
    @Test fun excessive_height_is_rejected() = assertCode("INVALID_PAYLOAD", message("reportHeight", height(JsonPrimitive(20001))))
    @Test fun stale_screen_cannot_report_height() = assertCode("STALE_SCREEN", message("reportHeight", height(JsonPrimitive(100)), screen="previous"))
    @Test fun repeated_height_reports_do_not_exhaust_mutation_capacity() {
        repeat(513) { assertTrue(receive(message("reportHeight", height(JsonPrimitive(100)), id="height-$it")).getValue("ok").jsonPrimitive.boolean) }
        val reject = buildJsonObject { put("packageId", "p1"); put("expectedRevision", 2); put("commandId", "reject-1") }
        assertTrue(receive(message("scheduleReject", reject, id="reject")).getValue("ok").jsonPrimitive.boolean)
    }
    @Test fun approval_is_not_a_bridge_command() = assertCode("UNSUPPORTED_COMMAND", message("approve", target()))

}
