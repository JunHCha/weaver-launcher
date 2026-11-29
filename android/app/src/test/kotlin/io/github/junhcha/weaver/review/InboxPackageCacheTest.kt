/** Unreadable packages do not make healthy approval documents expensive to refresh. */
package io.github.junhcha.weaver.review

import io.github.junhcha.weaver.approval.approvalRows
import io.github.junhcha.weaver.courier.CourierClient
import io.github.junhcha.weaver.courier.CourierFolder
import io.github.junhcha.weaver.inbox.InboxDatabase
import io.github.junhcha.weaver.schema.ReviewPackage
import io.github.junhcha.weaver.schema.WeaverCodec
import io.github.junhcha.weaver.transport.SpoolFolder
import java.io.File
import java.io.InputStream
import java.time.ZoneId
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class InboxPackageCacheTest {
    @get:Rule val temporary = TemporaryFolder()

    @Test fun unreadablePackageDoesNotInvalidateHealthyNeighbors() {
        val spool = SpoolFolder(temporary.newFolder("spool"))
        val reads = mutableMapOf<String, Int>()
        val folder = object : CourierFolder by spool {
            override fun read(folder: String, name: String): InputStream {
                reads[name] = (reads[name] ?: 0) + 1
                return spool.read(folder, name)
            }
        }
        val sample = CourierClient.decoded<ReviewPackage>(
            File(System.getProperty("weaver.schemaDir"), "examples/ReviewPackage.json").readText())
        val packages = (0 until 38).map { sample.copy(packageId = "approval-$it") }
        val items = packages.map { InboxDatabase.ReviewItem(it.packageId, it.revision, "요약", "검토", false, 0) }
        packages.forEachIndexed { index, p ->
            val bytes = if (index == 37) "invalid".toByteArray() else WeaverCodec.encode(p).toByteArray()
            spool.put("proposals", "${p.packageId}.r${p.revision}.json", bytes)
        }
        val cache = InboxPackageCache()
        val store = ReviewStore(temporary.newFolder("reviews"))
        val first = cache.open(folder, store, items, "test")
        val second = cache.open(folder, store, items, "test")
        val rows = approvalRows(items, second, emptyList(), emptyList(), emptyMap(), ZoneId.of("Asia/Seoul"))
        assertEquals(37, rows.count { it.readable })
        assertEquals("문서 확인 필요", rows.single { !it.readable }.badge)
        packages.take(37).forEach { p -> assertEquals(1, reads["${p.packageId}.r${p.revision}.json"]) }
        val bad = packages.last()
        assertNull(first[bad.packageId])
        assertEquals(2, reads["${bad.packageId}.r${bad.revision}.json"])
        spool.put("proposals", "${bad.packageId}.r${bad.revision}.json", WeaverCodec.encode(bad).toByteArray())
        assertEquals(bad, cache.open(folder, store, items, "test")[bad.packageId])
    }
}
