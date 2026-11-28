/**
 * Scenario responses retain the server's wire contract: derived responses must still validate the
 * original request body and If-Match header. HTTP failures and delayed responses cross the real
 * HTTPS adapter, remain observable in the request log, and can be cleared for recovery.
 */
package io.github.junhcha.weaver.contract

import io.github.junhcha.weaver.transport.ApiException
import io.github.junhcha.weaver.transport.ContractFixtures
import io.github.junhcha.weaver.transport.FakeMobileServer
import io.github.junhcha.weaver.transport.Fx
import io.github.junhcha.weaver.transport.HttpsMobileApi
import io.github.junhcha.weaver.transport.UnreachableException
import org.junit.Assert.*
import org.junit.Test

class MobileHarnessContractTest {
    @Test fun derivedResponseStillRefusesAnIncorrectApprovalBody() {
        FakeMobileServer().use { server ->
            server.serve(FakeMobileServer.Scenario(listOf(ContractFixtures["reviews.verdict_accepted"].derived { it })))
            val api = HttpsMobileApi(FakeMobileServer.pairing(server))
            val error = assertThrows(ApiException::class.java) {
                api.putVerdict(Fx.pkg, 1, "{}".toByteArray(), Fx.reviewEtag)
            }
            assertEquals(400, error.status)
            assertEquals("fixture_request_mismatch", error.code)
            assertTrue(server.mismatches.single().contains("body: expected"))
            assertThrows(IllegalStateException::class.java) { server.verifyNoMismatches() }
            assertEquals("{}", server.recordedRequests().single().body)
        }
    }

    @Test fun httpFailureIsRecordedAndClearingItRestoresTheScenario() {
        FakeMobileServer().use { server ->
            server.serve(FakeMobileServer.Scenario("reviews.list"))
            server.failWith("/reviews", "errors.whois_unavailable")
            val api = HttpsMobileApi(FakeMobileServer.pairing(server))
            val error = assertThrows(ApiException::class.java) { api.reviews() }
            assertEquals(503, error.status)
            assertTrue(error.retryable)
            server.clearFailures()
            assertEquals(Fx.pkg, api.reviews().single().packageId)
            server.verifyRequests("GET /mobile/v1/reviews", "GET /mobile/v1/reviews")
            assertThrows(IllegalStateException::class.java) { server.verifyRequests("GET /mobile/v1/reviews") }
        }
    }

    @Test fun delayedResponseTimesOutAndCanBeRetriedWithoutLosingTheRequestRecord() {
        FakeMobileServer().use { server ->
            server.serve(FakeMobileServer.Scenario("reviews.list"))
            val pairing = FakeMobileServer.pairing(server)
            val impatient = HttpsMobileApi(pairing, connectTimeoutMs = 10_000, readTimeoutMs = 300)
            val patient = HttpsMobileApi(pairing, connectTimeoutMs = 10_000, readTimeoutMs = 10_000)
            impatient.capabilities() // Establish TLS before injecting the read delay.
            server.delayResponse("/reviews", 10_000)
            assertThrows(UnreachableException::class.java) { impatient.reviews() }
            server.clearFailures()
            assertEquals(Fx.pkg, patient.reviews().single().packageId)
            server.verifyRequests("GET /mobile/v1/capabilities", "GET /mobile/v1/reviews", "GET /mobile/v1/reviews")
        }
    }
}
