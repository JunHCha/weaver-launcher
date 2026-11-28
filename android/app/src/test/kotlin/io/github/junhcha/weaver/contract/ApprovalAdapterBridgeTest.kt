package io.github.junhcha.weaver.contract

import android.content.Context
import androidx.test.core.app.ApplicationProvider
import io.github.junhcha.weaver.approval.ApprovalAdapter
import io.github.junhcha.weaver.approval.ApprovalInput
import io.github.junhcha.weaver.specification.MobileWorld
import io.github.junhcha.weaver.specification.ReviewScenario
import io.github.junhcha.weaver.ui.approvalPairingStamp
import io.github.junhcha.weaver.ui.ApprovalAdapterPort
import io.github.junhcha.weaver.ui.ApprovalBridge
import java.time.ZoneId
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.*
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** A bridge backed by the real adapter exposes a snapshot and rejects missing revisions safely. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class ApprovalAdapterBridgeTest {
    @Test fun missing_package_cannot_open_or_escape_as_native_exception() = runBlocking {
        val context = ApplicationProvider.getApplicationContext<Context>()
        var opened = false
        val port = ApprovalAdapterPort(ApprovalAdapter(context), emptyMap(), ZoneId.of("Asia/Seoul"), "generation", { opened = true }, {})
        val bridge = ApprovalBridge("screen", port)
        val request = """{"bridgeVersion":1,"requestId":"one","screenInstanceId":"screen","type":"openReview","payload":{"packageId":"missing","expectedRevision":1}}"""
        val reply = Json.parseToJsonElement(bridge.receive(request)).jsonObject
        assertEquals("COMMAND_FAILED", reply.getValue("error").jsonObject.getValue("code").jsonPrimitive.content)
        assertFalse(opened)
    }
    @Test fun real_adapter_snapshot_has_generation_and_rows() = runBlocking {
        val context = ApplicationProvider.getApplicationContext<Context>()
        val port = ApprovalAdapterPort(ApprovalAdapter(context), emptyMap(), ZoneId.of("Asia/Seoul"), "generation", {}, {})
        val first = port.snapshot()
        val second = port.snapshot()
        assertEquals("generation", first.getValue("generation").jsonPrimitive.content)
        assertTrue(first.getValue("rows") is JsonArray)
        assertTrue(second.getValue("stateVersion").jsonPrimitive.long > first.getValue("stateVersion").jsonPrimitive.long)
    }
    @Test fun rejected_review_can_be_undone_and_approved() {
        val context = ApplicationProvider.getApplicationContext<Context>()
        MobileWorld(context, ReviewScenario.pendingWithUnreadablePackage()).use { world ->
            world.pairForReviews(); world.synchronize()
            runBlocking {
                val adapter = ApprovalAdapter(context)
                val row = adapter.snapshot().rows.first { it.readable }
                val port = ApprovalAdapterPort(adapter, emptyMap(), ZoneId.of("Asia/Seoul"), "generation", {}, {})
                val bridge = ApprovalBridge("screen", port)
                fun request(type: String, id: String, extra: JsonObject) = buildJsonObject {
                    put("bridgeVersion", 1); put("requestId", id); put("screenInstanceId", "screen"); put("type", type)
                    put("payload", buildJsonObject { put("packageId", row.packageId); put("expectedRevision", row.revision); extra.forEach { (k,v) -> put(k,v) } })
                }.toString()
                val reject = Json.parseToJsonElement(bridge.receive(request("scheduleReject", "one", buildJsonObject { put("commandId", "command") }))).jsonObject
                assertTrue(reject.getValue("ok").jsonPrimitive.boolean)
                val pending = adapter.snapshot().rows.first { it.packageId == row.packageId }.pendingReject!!
                val undo = Json.parseToJsonElement(bridge.receive(request("undoReject", "two", buildJsonObject { put("undoId", pending.fireAt.toString()) }))).jsonObject
                assertTrue(undo.getValue("ok").jsonPrimitive.boolean)
                assertNull(adapter.snapshot().rows.first { it.packageId == row.packageId }.pendingReject)
                val document = adapter.getReview(row.packageId, row.revision).document
                val answers = document.review.questions.map { it.choices.first() }
                val record = adapter.submit(document, ApprovalInput(answers, document.review.draftBody))
                assertEquals(row.packageId, record.verdict.packageId)
            }
        }
    }

    @Test fun a_pairing_change_invalidates_even_a_previously_cached_request() = runBlocking {
        val context = ApplicationProvider.getApplicationContext<Context>()
        val transport = context.getSharedPreferences("transport", Context.MODE_PRIVATE)
        val courier = context.getSharedPreferences("courier", Context.MODE_PRIVATE)
        transport.edit().putString("token", "sealed-before").commit()
        val stamp = approvalPairingStamp(transport, courier)
        val port = ApprovalAdapterPort(ApprovalAdapter(context), emptyMap(), ZoneId.of("Asia/Seoul"), "generation", {}, {})
        val bridge = ApprovalBridge("screen", port) { stamp == approvalPairingStamp(transport, courier) }
        val request = """{"bridgeVersion":1,"requestId":"same","screenInstanceId":"screen","type":"ready","payload":{}}"""
        assertTrue(Json.parseToJsonElement(bridge.receive(request)).jsonObject.getValue("ok").jsonPrimitive.boolean)
        transport.edit().putString("token", "sealed-after").commit()
        val reply = Json.parseToJsonElement(bridge.receive(request)).jsonObject
        assertEquals("STALE_SCREEN", reply.getValue("error").jsonObject.getValue("code").jsonPrimitive.content)
        transport.edit().remove("token").commit()
        Unit
    }

}
