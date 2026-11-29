/** Older read clients continue to accept cards with added source metadata. */
package io.github.junhcha.weaver.schema

import java.io.File
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import org.junit.Assert.assertEquals
import org.junit.Test

@Serializable
private data class LegacyResultCard(
    @SerialName("card_id") val cardId: String, val day: String, val key: String, val sphere: String,
    val headline: String, val bullets: List<String>, val people: Long, val sources: Long,
    val counterparts: List<String>, val channels: List<String>, val due: String?,
    @SerialName("due_label") val dueLabel: String?, @SerialName("due_kind") val dueKind: String?,
    @SerialName("thread_ids") val threadIds: List<String>, val link: JsonElement?, val reflecting: Boolean,
)

class ResultCardCompatibilityTest {
    @Test fun olderReadClientAcceptsAdditionalMetadata() {
        val json = Json { ignoreUnknownKeys = true }
        val fixture = File(requireNotNull(System.getProperty("weaver.mobileFixtureDir")), "results.json").readText()
        val card = Json.parseToJsonElement(fixture).jsonObject.getValue("cases").jsonArray.first().jsonObject
            .getValue("response").jsonObject.getValue("body").jsonObject.getValue("items").jsonArray.first().jsonObject
        val expanded = JsonObject(card + mapOf(
            "occurred_at" to JsonPrimitive("2026-11-12T09:00:00Z"),
            "channel_counts" to JsonObject(mapOf("call" to JsonPrimitive(1))),
            "source_channels" to JsonObject(mapOf("src_1" to JsonPrimitive("call"))),
        ))
        assertEquals("견적 회신", json.decodeFromJsonElement(LegacyResultCard.serializer(), expanded).headline)
    }

    @Test fun currentClientDecodesTheServersSourceMetadataExactly() {
        val fixture = File(requireNotNull(System.getProperty("weaver.mobileFixtureDir")), "results.json").readText()
        val first = Json.parseToJsonElement(fixture).jsonObject.getValue("cases").jsonArray.first().jsonObject
            .getValue("response").jsonObject.getValue("body").jsonObject.getValue("items").jsonArray.first()
        val card = Json.decodeFromJsonElement(ResultCard.serializer(), first)
        assertEquals("a UTC Z time as the server writes it", "2026-11-11T23:30:00Z", card.occurredAt)
        assertEquals(mapOf("call" to 1L), card.channelCounts)
        assertEquals(mapOf("src_00000000000000000000000001" to "call"), card.sourceChannels)
    }
}
