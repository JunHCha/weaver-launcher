package io.github.junhcha.weaver.transport

import io.github.junhcha.weaver.courier.CourierClient
import io.github.junhcha.weaver.pipeline.PipelineCache
import io.github.junhcha.weaver.schema.PipelineItem
import java.io.File
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonPrimitive
import org.junit.After
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** The new read calls and the checkpoint PUT, exactly as the contract fixtures record them. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class FeedApiContractTest {
    @get:Rule val tmp = TemporaryFolder()
    private val server = FakeMobileServer()
    private val api by lazy { HttpsMobileApi(FakeMobileServer.pairing(server), connectTimeoutMs = 1000, readTimeoutMs = 1000) }
    private val id = "src_00000000000000000000000001"
    private val kinds = setOf("review", "action", "alert", "pipeline", "wiki", "fabric")

    @After fun stop() { server.close(); assertEquals(emptyList<String>(), server.mismatches.toList()) }

    @Test fun pipelineListItemNotModifiedAndNotFound() {
        server.serve("pipeline.list", "pipeline.item", "pipeline.item_not_modified", "pipeline.item_not_found", "pipeline.files_route")
        val rows = api.readPipeline(null, 500)
        assertEquals(1, rows.items.size)
        CourierClient.decoded<PipelineItem>(rows.items.single().toString())
        val etag = ContractFixtures["pipeline.item"].responseHeaders.getValue("etag")
        val fetched = api.readPipelineItem(id, null)!!
        assertEquals(etag, fetched.etag)
        assertNull("304: the cached body is still current", api.readPipelineItem(id, etag))
        assertEquals("pipeline_not_found", assertThrows(ApiException::class.java) { api.readPipelineItem("missing", null) }.code)
    }

}
