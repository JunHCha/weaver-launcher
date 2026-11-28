package io.github.junhcha.weaver.contract

import android.content.Context
import androidx.test.core.app.ApplicationProvider
import io.github.junhcha.weaver.approval.ApprovalAdapter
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
}
