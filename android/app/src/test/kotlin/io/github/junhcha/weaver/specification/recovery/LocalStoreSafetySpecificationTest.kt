/**
 * Pending edits survive rejected upgrades and downgrades and a store reopen.
 * Database opening and writes run off the main thread, and failed local writes
 * return a recoverable error to the user.
 */
package io.github.junhcha.weaver.phone

import androidx.test.core.app.ApplicationProvider
import io.github.junhcha.weaver.transport.ApiException
import io.github.junhcha.weaver.transport.ContractFixtures
import io.github.junhcha.weaver.transport.MobileApi
import java.lang.reflect.Proxy
import java.time.Instant
import java.time.LocalDate
import java.util.UUID
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.*
import org.junit.After
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class LocalStoreSafetySpecificationTest {
    private val name = "now-${UUID.randomUUID()}.db"
    private val store = NowStore(ApplicationProvider.getApplicationContext(), name)
    private val server = "server-one"
    private var clock = Instant.parse("2026-11-19T00:00:00Z")
    private var supported = true
    private var scope = true
    private var raw = ContractFixtures["request_handling.now_since_seq"].responseBody!!.jsonObject
    private var failRead = false
    private var tooLarge = false
    private var editError: Exception? = null
    private var readError: ApiException? = null
    private val reads = mutableListOf<Pair<Long?, String?>>()
    private val sent = mutableListOf<Pair<String, JsonObject>>()
    private val unused = Proxy.newProxyInstance(MobileApi::class.java.classLoader, arrayOf(MobileApi::class.java)) { _, method, _ -> error("unexpected ${method.name}") } as MobileApi
    private val api = object : MobileApi by unused {
        override fun capabilities() = buildJsonObject {
            put("server_id", server)
            put("features", buildJsonObject { put("thread_handling", supported) })
            put("device", buildJsonObject { put("scopes", JsonArray(if (scope) listOf(JsonPrimitive("edit")) else emptyList())) })
        }
        override fun now(afterSeq: Long?, fabricEpoch: String?): JsonObject {
            reads += afterSeq to fabricEpoch
            if (tooLarge) throw ApiException(200, "response_too_large", false)
            if (failRead) throw java.io.IOException("offline")
            if (afterSeq != null && readError != null) { val error = readError!!; readError = null; throw error }
            return raw
        }
        override fun edit(path: String, body: JsonObject): JsonObject {
            sent += path to body
            editError?.let { throw it }
            return ContractFixtures["request_handling.${path.substringAfterLast('/')}"].responseBody!!.jsonObject
        }
    }
    private fun controller(serverId: String = server) = NowController(serverId, { api }, store) { clock }
    private fun change(vararg fields: Pair<String, JsonElement>) { raw = JsonObject(raw.toMutableMap().apply { putAll(fields) }) }
    private fun editThread(transform: (JsonObject) -> JsonObject) {
        change("recent" to JsonArray(raw.getValue("recent").jsonArray.mapIndexed { index, item ->
            if (index != 0) item else JsonObject(item.jsonObject.toMutableMap().apply { put("thread", transform(item.jsonObject.getValue("thread").jsonObject)) })
        }))
    }
    @After fun close() { store.close() }

    @Test fun databaseOpenAndLocalWritesAreDispatchedOffMain() = runBlocking {
        val main = android.os.Looper.getMainLooper().thread
        val opened = java.util.concurrent.atomic.AtomicInteger()
        val guarded = object : NowStore(ApplicationProvider.getApplicationContext(), "guarded-${UUID.randomUUID()}.db") {
            override fun onOpen(db: android.database.sqlite.SQLiteDatabase) {
                assertNotEquals(main, Thread.currentThread())
                opened.incrementAndGet()
                super.onOpen(db)
            }
        }
        guarded.use {
            val controller = NowController(server, { api }, guarded) { clock }
            assertEquals(0, opened.get())
            controller.refresh()
            assertEquals(1, opened.get())
            guarded.close() // force a reopen on the next local write
            assertTrue(controller.hide(controller.snapshot!!.threads.first()))
            assertEquals(2, opened.get())
        }
    }

    @Test fun migrationsRefuseToDropAPendingJournal() = runBlocking {
        val controller = controller(); controller.refresh()
        editError = java.io.IOException("lost")
        controller.submit(controller.snapshot!!.threads.first(), "complete", "완료")
        val before = store.operations(server)
        assertThrows(android.database.sqlite.SQLiteException::class.java) { store.onUpgrade(store.writableDatabase, 1, 2) }
        assertThrows(android.database.sqlite.SQLiteException::class.java) { store.onDowngrade(store.writableDatabase, 2, 1) }
        assertEquals(before, store.operations(server))
        store.close()
        NowStore(ApplicationProvider.getApplicationContext(), name).use { reopened ->
            assertEquals(before, reopened.operations(server))
        }
    }

    @Test fun failedLocalDatabaseWriteReturnsFalseAndPublishesGuidance() = runBlocking {
        val controller = controller(); controller.refresh()
        store.writableDatabase.execSQL("DROP TABLE view_state")
        assertFalse(controller.hide(controller.snapshot!!.threads.first()))
        assertFalse(controller.restore(controller.snapshot!!.threads.first()))
        assertFalse(controller.snooze(controller.snapshot!!.threads.first(), clock.plusSeconds(60)))
        assertEquals("local_storage_error", controller.uiState.value.problem)
    }
}
