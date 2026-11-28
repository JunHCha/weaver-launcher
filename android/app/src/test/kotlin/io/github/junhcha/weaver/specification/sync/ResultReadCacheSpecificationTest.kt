/**
 * A validated document survives reopening and remains readable offline; a 304
 * confirms the cached value without replacing it.
 */
package io.github.junhcha.weaver.phone

import io.github.junhcha.weaver.transport.FakeMobileServer
import io.github.junhcha.weaver.transport.HttpsMobileApi
import java.time.Instant
import kotlinx.coroutines.runBlocking
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class ResultReadCacheSpecificationTest {
    @get:Rule val tmp = TemporaryFolder()
    private val server = FakeMobileServer()
    private val clock = Instant.parse("2026-11-12T09:00:00Z")
    private val id = "5f19b95b9ab4aa0142341ad1"

    @After fun stop() { server.close(); assertEquals(emptyList<String>(), server.mismatches.toList()) }

    private val problems = mutableListOf<String?>()

    private fun client(live: Boolean = true, dir: java.io.File = tmp.root) =
        ResultClient({ if (live) HttpsMobileApi(FakeMobileServer.pairing(server), connectTimeoutMs = 500, readTimeoutMs = 1000) else null }, dir,
            { clock }, { problems += it })

    @Test fun documentUsesEtagAndCacheOffline() = runBlocking {
        server.serve("results.document", "results.document_not_modified")
        val client = client()
        val first = client.document(id)!!
        assertNull(first.offlineSince)
        assertEquals("네트워크", first.value.title)
        val second = client.document(id)!!
        assertEquals("304 keeps the same value", first.value, second.value)
        assertNull("a 304 confirms the copy is current", second.offlineSince)
        server.offline = true
        val offline = client().document(id)!!
        assertEquals(first.value, offline.value)
        assertEquals(clock, offline.offlineSince)
        assertNull("never fetched, never cached", client.document("other-document"))
    }
}
