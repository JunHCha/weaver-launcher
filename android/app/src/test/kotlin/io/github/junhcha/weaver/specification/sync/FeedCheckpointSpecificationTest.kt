/**
 * Feed pages advance only after their changes and dependent refreshes commit.
 * Unknown kinds and failed lists retain the last safe cursor; a changed epoch
 * restarts a snapshot, and failed remote checkpoints retry the durable cursor.
 * An unchanged HTTP body remains readable on 304.
 */
package io.github.junhcha.weaver.transport

import io.github.junhcha.weaver.pipeline.PipelineCache
import java.io.File
import java.lang.reflect.Proxy
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import org.junit.Assert.*
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** The feed client against a scripted server whose bodies come from the shared contract fixtures. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class FeedCheckpointSpecificationTest {
    @get:Rule val tmp = TemporaryFolder()
    private lateinit var store: FeedStore
    private lateinit var cache: PipelineCache
    private val api = FakeFeedApi()
    private val refreshed = mutableListOf<String>()
    private val failRefresh = mutableSetOf<String>()
    private val invalid = mutableListOf<String>()

    private val epoch = "ep_00000000000000000000000000000001"
    private fun cursor(seq: Long, pin: String = "728c5870") = "$epoch.$seq.$pin"
    private val sourceId = "src_00000000000000000000000001"
    private val item: JsonObject get() = Fx.json("pipeline.item")
    private fun revision(n: Int, id: String = sourceId) = JsonObject(item + ("revision" to JsonPrimitive(n)) + ("source_id" to JsonPrimitive(id)))
    private val etag: String get() = ContractFixtures["pipeline.item"].responseHeaders.getValue("etag")

    @Before fun setup() {
        store = FeedStore(File(tmp.newFolder("feed"), "feed.json"))
        cache = PipelineCache(tmp.newFolder("cache"))
    }

    private fun entry(seq: Long, kind: String, id: String, op: String = "upsert", revision: Long? = null, body: JsonObject? = null) =
        FeedEntry(seq, kind, id, revision, op, body)

    private fun page(vararg entries: FeedEntry, next: Long = entries.lastOrNull()?.seq ?: 0, more: Boolean = false) =
        FeedEnvelope(epoch, entries.toList(), cursor(next), more)

    private fun sync(vararg kinds: String, cacheOverride: PipelineCache = cache) = FeedSync(
        api, store, cacheOverride, kinds.toSet(),
        refresh = { kind -> refreshed += kind; kind !in failRefresh },
        guard = { _, block -> try { block(); true } catch (_: ApiException) { false } },
        onInvalid = { key, _ -> invalid += key },
        now = { 1000L },
    )

    @Test fun snapshotReplacesThePipelineListRefreshesTheListKindsAndCheckpointsTheEndOfTheFeed() {
        api.list = listOf(item)
        api.feed += page(entry(1, "pipeline", sourceId, revision = 1, body = buildJsonObject { put("etag", etag) }),
            entry(2, "alert", "alt_1"), entry(3, "review", "pkg_a", revision = 1), next = 4)
        assertEquals(FeedOutcome.COMPLETE, sync("review", "action", "alert", "pipeline").run())
        assertEquals(listOf(sourceId), cache.items().map { it.sourceId })
        assertEquals("the listing already holds revision 1, so the hint costs no second request", 0, api.itemCalls.size)
        assertEquals(setOf("review", "action", "alert"), refreshed.toSet())
        assertEquals(cursor(4), store.load().cursor)
        assertEquals(listOf(cursor(4)), api.checkpoints)
        assertEquals(cursor(4), store.load().checkpointed)
        assertEquals(setOf("action", "alert", "pipeline", "review"), api.askedKinds.single())
    }

    @Test fun incrementalHintFetchesWithTheCachedEtagAndKeepsTheBodyOn304() {
        cache.put(sourceId, item, etag, 1)
        store.update { FeedData(cursor = cursor(1), kinds = "pipeline") }
        api.feed += page(entry(2, "pipeline", sourceId, revision = 1, body = buildJsonObject { put("etag", etag) }))
        assertEquals(FeedOutcome.COMPLETE, sync("pipeline").run())
        assertTrue("an unchanged hint is not fetched", api.itemCalls.isEmpty())
        api.feed += page(entry(3, "pipeline", sourceId, revision = 2, body = buildJsonObject { put("etag", "\"new\"") }))
        api.item = null // 304
        assertEquals(FeedOutcome.COMPLETE, sync("pipeline").run())
        assertEquals(listOf(sourceId to etag), api.itemCalls)
        assertEquals(1L, cache.cached(sourceId)!!.revision)
        assertTrue(cache.status().applying.isEmpty())
        api.feed += page(entry(4, "pipeline", sourceId, revision = 2, body = buildJsonObject { put("etag", "\"new\"") }))
        api.item = Versioned(revision(2).toString().toByteArray(), "\"new\"")
        assertEquals(FeedOutcome.COMPLETE, sync("pipeline").run())
        assertEquals(2L, cache.cached(sourceId)!!.revision)
        assertEquals("\"new\"", cache.cached(sourceId)!!.etag)
    }

    @Test fun anUnknownKindStopsTheCheckpointRightBeforeItAndLaterEntriesAreNotApplied() {
        store.update { FeedData(cursor = cursor(1), kinds = "pipeline") }
        api.feed += page(entry(2, "pipeline", sourceId, "tombstone"), entry(3, "hologram", "h1"),
            entry(4, "pipeline", "src_00000000000000000000000002", "tombstone"), next = 5)
        cache.put("src_00000000000000000000000002", revision(1, "src_00000000000000000000000002"), null, 1)
        assertEquals(FeedOutcome.STOPPED, sync("pipeline").run())
        assertEquals("the cursor stops after the last applied entry, never past the unknown one", cursor(2), store.load().cursor)
        assertEquals(listOf(cursor(2)), api.checkpoints)
        assertEquals("feed_kind_unsupported", store.load().stopped)
        assertNotNull("the entry after the unknown kind was not applied", cache.cached("src_00000000000000000000000002"))
    }

    @Test fun aFailedListRefreshHoldsTheCursorBeforeItsFirstEntryAndTheOtherKindsStillRan() {
        store.update { FeedData(cursor = cursor(1), kinds = "action,review") }
        failRefresh += "review"
        api.feed += page(entry(2, "action", "act_1"), entry(3, "review", "pkg_a", revision = 1), entry(4, "action", "act_2"))
        assertEquals(FeedOutcome.STOPPED, sync("review", "action").run())
        assertEquals(setOf("review", "action"), refreshed.toSet())
        assertEquals(cursor(2), store.load().cursor)
        assertEquals("feed_refresh_failed", store.load().stopped)
    }

    @Test fun aListThatChangesWhileItIsReadRestartsFromNothingAndNeverAppliesAPartialList() {
        api.listErrors += ApiException(410, "cursor_expired", false)
        api.list = listOf(item)
        api.feed += page(next = 1)
        assertEquals(FeedOutcome.COMPLETE, sync("pipeline").run())
        assertEquals(2, api.listCalls)
        assertEquals(1, cache.items().size)
    }

    @Test fun aFailedCheckpointPutIsRetriedLaterWithoutUndoingTheLocalCommit() {
        store.update { FeedData(cursor = cursor(1), kinds = "alert") }
        api.feed += page(entry(2, "alert", "alt_1"))
        api.checkpointErrors += ApiException(503, "unavailable", true)
        assertEquals(FeedOutcome.COMPLETE, sync("alert").run())
        assertEquals(cursor(2), store.load().cursor)
        assertNull(store.load().checkpointed)
        api.feed += page(next = 2)
        sync("alert").run()
        assertEquals(cursor(2), store.load().checkpointed)
    }

    @Test fun pagesAreFollowedUntilTheFeedEndsAndEachPageCommits() {
        store.update { FeedData(cursor = cursor(1), kinds = "alert") }
        api.feed += page(entry(2, "alert", "a"), more = true)
        api.feed += page(entry(3, "alert", "b"))
        assertEquals(FeedOutcome.COMPLETE, sync("alert").run())
        assertEquals(listOf<String?>(cursor(1), cursor(2)), api.askedCursors)
        assertEquals(cursor(3), store.load().cursor)
        assertEquals("the list is refreshed once, after the last page", listOf("alert"), refreshed)
    }

    @Test fun aChangedEpochRestartsFromASnapshotAndThePipelineListIsReplaced() {
        cache.put("src_gone", revision(1, "src_gone"), null, 1)
        store.update { FeedData(cursor = cursor(5), kinds = "pipeline") }
        val other = "ep_00000000000000000000000000000002"
        api.feed += FeedEnvelope(other, emptyList(), "$other.1.728c5870", false)
        api.list = listOf(item)
        api.feed += FeedEnvelope(other, emptyList(), "$other.1.728c5870", false)
        assertEquals(FeedOutcome.COMPLETE, sync("pipeline").run())
        assertEquals(listOf<String?>(cursor(5), null), api.askedCursors)
        assertEquals(listOf(sourceId), cache.items().map { it.sourceId })
        assertEquals("$other.1.728c5870", store.load().cursor)
    }

    private class FakeFeedApi : MobileApi by (Proxy.newProxyInstance(MobileApi::class.java.classLoader, arrayOf(MobileApi::class.java)) { _, m, _ ->
        error("unexpected ${m.name}") } as MobileApi) {
        val feed = ArrayDeque<FeedEnvelope>()
        val changeErrors = ArrayDeque<ApiException>()
        val checkpointErrors = ArrayDeque<ApiException>()
        val listErrors = ArrayDeque<ApiException>()
        var list: List<JsonObject> = emptyList()
        var listCalls = 0
        var afterPages: () -> Unit = {}
        var item: Versioned? = null
        var itemFor: ((String) -> Versioned?)? = null
        val itemCalls = mutableListOf<Pair<String, String?>>()
        val checkpoints = mutableListOf<String>()
        val askedCursors = mutableListOf<String?>()
        val askedKinds = mutableListOf<Set<String>>()
        val other = mutableListOf<String>()

        override fun changes(cursor: String?, kinds: Set<String>, limit: Int): FeedEnvelope {
            askedCursors += cursor; askedKinds += kinds
            afterPages()
            changeErrors.removeFirstOrNull()?.let { throw it }
            return feed.removeFirstOrNull() ?: error("no scripted page")
        }
        override fun putCheckpoint(cursor: String) {
            checkpointErrors.removeFirstOrNull()?.let { throw it }
            checkpoints += cursor
        }
        override fun readPipeline(cursor: String?, limit: Int): Page {
            listCalls++
            listErrors.removeFirstOrNull()?.let { throw it }
            return Page(list, null)
        }
        override fun readPipelineItem(sourceId: String, etag: String?): Versioned? {
            itemCalls += sourceId to etag
            return itemFor?.invoke(sourceId) ?: item
        }
    }
}
