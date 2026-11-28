/**
 * A phone receives synthetic reviews over pinned HTTPS without selecting a SAF folder. Production
 * workers, SQLite, spool, review journal and codecs retain their real behavior; only the remote
 * server, Keystore and automatic scheduling are replaced. Tests explicitly advance worker runs.
 */
package io.github.junhcha.weaver.specification

import android.content.Context
import androidx.work.Configuration
import androidx.work.ListenableWorker
import androidx.work.Worker
import androidx.work.WorkerFactory
import androidx.work.WorkerParameters
import androidx.work.testing.SynchronousExecutor
import androidx.work.testing.WorkManagerTestInitHelper
import io.github.junhcha.weaver.courier.CourierWorker
import io.github.junhcha.weaver.storage.AppStorage
import io.github.junhcha.weaver.transport.FakeMobileServer
import io.github.junhcha.weaver.transport.HttpsMobileApi
import io.github.junhcha.weaver.transport.ReverseBox
import io.github.junhcha.weaver.transport.TransportRuntime
import java.io.File
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withContext

class MobileWorld(val context: Context, scenario: FakeMobileServer.Scenario) : AutoCloseable {
    val server = FakeMobileServer()
    private val previousApi = TransportRuntime.apiFactory
    private val previousSecrets = TransportRuntime.secretBox

    init {
        io {
            listOf("transport", "transport-last", "courier").forEach {
                context.getSharedPreferences(it, Context.MODE_PRIVATE).edit().clear().commit()
            }
            listOf("courier.sqlite3", "inbox.sqlite3").forEach { context.deleteDatabase(it); File(context.filesDir, it).delete() }
            AppStorage.exchangeDir(context).deleteRecursively()
            TransportRuntime.secretBox = { ReverseBox() }
            TransportRuntime.apiFactory = { HttpsMobileApi(it, connectTimeoutMs = 10_000, readTimeoutMs = 10_000) }
            val factory = object : WorkerFactory() {
                override fun createWorker(appContext: Context, workerClassName: String, workerParameters: WorkerParameters): ListenableWorker =
                    object : Worker(appContext, workerParameters) { override fun doWork(): Result = Result.success() }
            }
            WorkManagerTestInitHelper.initializeTestWorkManager(context, Configuration.Builder()
                .setExecutor(SynchronousExecutor()).setWorkerFactory(factory).build())
            server.serve(scenario)
        }
    }

    fun pairForReviews() = io {
        server.capabilities(mapOf("capture" to "files", "review" to "http", "action" to "files"), feedKinds = setOf("review"))
        TransportRuntime.pair(context, FakeMobileServer.code(server))
    }

    fun synchronize() = io { CourierWorker.run(context, network = true) }

    override fun close() {
        try { server.close(); server.verifyNoMismatches() }
        finally {
            TransportRuntime.apiFactory = previousApi
            TransportRuntime.secretBox = previousSecrets
        }
    }

    companion object {
        fun <T> io(block: () -> T): T = runBlocking { withContext(Dispatchers.IO) { block() } }
    }
}
