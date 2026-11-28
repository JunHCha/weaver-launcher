/**
 * A review feed announces pending work. An unreadable package delivered before a valid package
 * must leave the valid review actionable. Approval is accepted first and is complete only after
 * the server reports its operation applied; the phone never invents Fabric or Wiki success.
 */
package io.github.junhcha.weaver.specification

import io.github.junhcha.weaver.transport.ContractFixtures
import io.github.junhcha.weaver.transport.FakeMobileServer
import io.github.junhcha.weaver.transport.FixtureCase
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject

object ReviewScenario {
    const val badPackage = "pkg_broken"
    val cursor: String get() = ContractFixtures["changes.incremental"].responseBody!!.jsonObject.getValue("next_cursor").let { (it as JsonPrimitive).content }

    fun pendingWithUnreadablePackage(): FakeMobileServer.Scenario {
        val listing = ContractFixtures["reviews.list"].derived { body ->
            val good = body.jsonObject.getValue("items").jsonArray.single()
            val bad = JsonObject(good.jsonObject + ("package_id" to JsonPrimitive(badPackage)))
            JsonObject(body.jsonObject + ("items" to JsonArray(listOf(bad, good))))
        }
        val broken = FixtureCase("reviews.unreadable", JsonObject(mapOf(
            "request" to JsonObject(mapOf("method" to JsonPrimitive("GET"),
                "path" to JsonPrimitive("/mobile/v1/reviews/$badPackage/revisions/1"))),
            "response" to JsonObject(mapOf("status" to JsonPrimitive(200),
                "headers" to JsonObject(mapOf("etag" to JsonPrimitive("\"broken\""))),
                "body" to JsonObject(ContractFixtures["reviews.get_revision"].responseBody!!.jsonObject + mapOf(
                    "package_id" to JsonPrimitive(badPackage), "schema_version" to JsonPrimitive(999))))),
        )))
        // A snapshot with the review hint from the server fixture; subsequent reads are empty.
        val snapshot = ContractFixtures["changes.snapshot"].derived { ContractFixtures["changes.incremental"].responseBody!! }
        return FakeMobileServer.Scenario(listOf(snapshot, ContractFixtures["changes.up_to_date"],
            ContractFixtures["changes.checkpoint"], listing, broken, ContractFixtures["reviews.get_revision"],
            ContractFixtures["reviews.verdict_accepted"], ContractFixtures["reviews.operation_queued"],
            ContractFixtures["reviews.operation_applied"]))
    }
}
