/**
 * Pairing accepts only validated HTTPS identities and stores the token sealed.
 * Losing the device key requires pairing again instead of reporting a connection.
 */
package io.github.junhcha.weaver.transport

import android.content.Context
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class PairingSpecificationTest {
    private val pki = TestPki.default
    private val token = "T".repeat(43)
    private lateinit var settings: TransportSettings
    private lateinit var context: Context

    private fun code(url: String = "https://100.106.199.83:8787", sha: String = pki.caSha256, der: ByteArray = pki.caDer,
                     t: String = token, v: Int = 1, serverId: String = "srv-1") =
        """{"v":$v,"server_url":"$url","server_id":"$serverId","device_id":"dev-1","token":"$t","ca_sha256":"$sha","ca_der_b64":"${
            java.util.Base64.getEncoder().encodeToString(der)}"}"""

    @Before fun setup() {
        context = ApplicationProvider.getApplicationContext()
        val prefs = context.getSharedPreferences("transport-test", Context.MODE_PRIVATE)
        prefs.edit().clear().commit()
        settings = TransportSettings(prefs, ReverseBox())
    }

    private fun sha(bytes: ByteArray) = java.security.MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it) }

    @Test fun parsesTheServersQrPayload() {
        val pairing = PairingCodec.parse(code())
        assertEquals("https://100.106.199.83:8787", pairing.baseUrl)
        assertEquals("srv-1", pairing.serverId); assertEquals("dev-1", pairing.deviceId)
        assertEquals(token, pairing.token)
        assertEquals(pki.caSha256, pairing.caSha256)
        assertArrayEquals(pki.caDer, pairing.caDer)
    }

    @Test fun rejectsPlainHttpWrongVersionBadCaAndOddAddresses() {
        val leafDer = pki.leaf("ip:127.0.0.1").getCertificate("server").encoded
        listOf(
            code(url = "http://100.106.199.83:8787"), code(v = 2), code(sha = "zz"), code(sha = "ab".repeat(32)),
            code(t = "short"), code(url = "https://user:pw@100.106.199.83:8787"),
            code(url = "https://100.106.199.83:8787/path?x=1"), "not json", "{}",
            code(der = byteArrayOf(1, 2, 3), sha = sha(byteArrayOf(1, 2, 3))),
            code(der = leafDer, sha = sha(leafDer)), // a leaf is not a CA: pairing must carry the CA
        ).forEach { text -> assertThrows(text, PairingException::class.java) { PairingCodec.parse(text) } }
    }

    @Test fun tokenIsStoredSealedAndRoundTrips() {
        settings.pair(PairingCodec.parse(code()))
        assertTrue(settings.paired)
        val raw = context.getSharedPreferences("transport-test", Context.MODE_PRIVATE).all.values.joinToString("|")
        assertFalse("token must not be stored in plain text", raw.contains(token))
        val back = settings.pairing()!!
        assertEquals(token, back.token); assertArrayEquals(pki.caDer, back.caDer)
    }

    @Test fun aLostKeystoreKeyMeansPairAgainNotConnected() {
        val prefs = context.getSharedPreferences("transport-test", Context.MODE_PRIVATE)
        TransportSettings(prefs, ReverseBox()).pair(PairingCodec.parse(code()))
        val broken = TransportSettings(prefs, LostKeyBox())
        assertFalse(broken.needsRepair)
        assertNull(broken.pairing())
        assertTrue("an unreadable token is never shown as connected", broken.needsRepair)
    }
}
