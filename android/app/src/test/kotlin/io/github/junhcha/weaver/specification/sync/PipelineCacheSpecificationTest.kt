/**
 * Pipeline entries remain cached until an explicit deletion or complete list
 * removes them; unreadable rows cannot masquerade as deletions.
 */
package io.github.junhcha.weaver.pipeline

import io.github.junhcha.weaver.transport.Fx
import java.io.File
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import org.junit.Assert.*
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class PipelineCacheSpecificationTest {
    @get:Rule val tmp = TemporaryFolder()
    private lateinit var dir: File
    private lateinit var cache: PipelineCache
    private val a = "src_00000000000000000000000001"
    private val b = "src_00000000000000000000000002"

    @Before fun setup() { dir = tmp.newFolder("cache"); cache = PipelineCache(dir) }

    private fun body(id: String, revision: Int = 1) =
        JsonObject(Fx.json("pipeline.item") + ("source_id" to JsonPrimitive(id)) + ("revision" to JsonPrimitive(revision)))

    @Test fun onlyATombstoneOrACompleteListRemovesItems() {
        cache.put(a, body(a), null, 1); cache.put(b, body(b), null, 1)
        cache.remove(a, 2)
        assertEquals(listOf(b), cache.items().map { it.sourceId })
        // A listing keeps an item whose row this build could not read, drops the rest, and may lower a revision.
        cache.put(a, body(a, 5), null, 3)
        val removed = cache.replaceAll(listOf(Triple(a, body(a, 1), null)), unreadable = setOf(b), now = 4)
        assertEquals(0, removed)
        assertEquals(1L, cache.cached(a)!!.revision)
        assertEquals(2, cache.replaceAll(emptyList(), emptySet(), 5))
        assertTrue(cache.items().isEmpty())
    }
}
