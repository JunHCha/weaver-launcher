package io.github.junhcha.weaver.transport

import java.io.InputStream
import java.util.concurrent.Executor
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.TimeUnit

/**
 * Reads `text/event-stream` frames. [next] returns the name of each dispatched event (`message` when the frame names
 * none); keep-alive comments, `id` and `retry` fields are skipped, and a frame cut off by the end of the stream is
 * dropped. A line longer than [MAX_LINE] characters is not a stream this phone reads.
 */
internal class SseStream(input: InputStream, private val disconnect: () -> Unit) : EventStream {
    private val reader = input.bufferedReader(Charsets.UTF_8)

    override fun next(): String? {
        var event: String? = null
        var data = false
        while (true) {
            val line = line() ?: return null
            if (line.isEmpty()) {
                if (data) return event ?: "message"
                event = null
                continue
            }
            if (line.startsWith(":")) continue
            val field = line.substringBefore(':')
            val value = line.substringAfter(':', "").removePrefix(" ")
            when (field) {
                "event" -> event = value
                "data" -> data = true
            }
        }
    }

    private var pendingCr = false

    /** One line without its terminator (`\n`, `\r\n` or `\r`), or null at the end of the stream. */
    private fun line(): String? {
        val out = StringBuilder()
        while (true) {
            val c = reader.read()
            if (c < 0) return if (out.isEmpty()) null else out.toString()
            if (pendingCr) { pendingCr = false; if (c == '\n'.code) continue }
            when (c) {
                '\n'.code -> return out.toString()
                '\r'.code -> { pendingCr = true; return out.toString() }
                else -> { out.append(c.toChar()); if (out.length > MAX_LINE) throw InvalidResponseException() }
            }
        }
    }

    /** Ends the connection; the input is not drained here, since the caller may be the main thread. */
    override fun close() = disconnect()

    companion object { const val MAX_LINE = 8192 }
}

/** Waiting for the stream: the current time and tasks run later. Production uses one scheduler thread, tests a virtual clock. */
interface StreamTimer {
    fun now(): Long
    fun after(delayMs: Long, task: () -> Unit): () -> Unit
}

/**
 * The change stream while the app is in front (`GET /events`). Every `changed` asks for one sync through [changed]
 * (signals that arrive while one is pending are merged), so the phone follows the server without waiting for its
 * periodic run; nothing else depends on the stream, and the periodic sync keeps working while it is closed.
 *
 * - [foreground] / [background] follow the visible screens. The stream opens on the first and closes [GRACE_MS] after
 *   the last one left, so a rotation or a recreated activity keeps the one stream it has; there is never a second.
 * - [connect] returns the API only while the phone is paired, does not need a new pairing and the server announced
 *   `features.events`; otherwise nothing is opened.
 * - A stream that lasted [HEALTHY_MS] and ended normally (the server's lifetime) is reopened at once. Lost connections,
 *   early ends and retryable errors wait [MIN_BACKOFF_MS], doubling up to [MAX_BACKOFF_MS]; a 503 waits at least its
 *   `Retry-After`. Leaving and coming back keeps both: the wait still running is kept and the backoff goes on where it
 *   was (only a healthy stream or a new pairing starts it over), and a stream closed on purpose does not lengthen it.
 * - A rejected token or node (401, `node_mismatch`) or a refused certificate goes to [refused] with `repair` and is
 *   never retried; other final refusals (403 `scope_denied`, 404) stop the stream until the app has left the front and
 *   comes back, or the pairing changes. Reading the capabilities again ([reconsider]) does not ask again.
 */
class ChangeStream(
    private val connect: () -> MobileApi?,
    private val changed: () -> Unit,
    private val refused: (code: String, repair: Boolean) -> Unit,
    private val timer: StreamTimer,
    private val reader: Executor,
) {
    private val lock = Any()
    private var visible = 0
    private var generation = 0L
    private var running = false
    private var current: EventStream? = null
    private var retry: (() -> Unit)? = null
    private var stopping: (() -> Unit)? = null
    private var kick: (() -> Unit)? = null
    private var backoff = MIN_BACKOFF_MS
    /** No attempt before this time (the backoff or `Retry-After` still running when the stream was closed). */
    private var resumeAt = 0L
    /** The server refused the stream for good; cleared when the stream is closed (the app left) or the pairing changes. */
    private var halted = false

    /** A stream is open right now (diagnostics and tests). */
    val open: Boolean get() = synchronized(lock) { current != null }

    fun foreground() = synchronized(lock) {
        visible++
        stopping?.invoke(); stopping = null
        if (!running && !halted) begin()
    }

    fun background() = synchronized(lock) {
        if (visible == 0) return
        visible--
        if (visible == 0 && stopping == null) stopping = timer.after(GRACE_MS) {
            synchronized(lock) { stopping = null; if (visible == 0) end() }
        }
    }

    /**
     * The server's capabilities were read again: start if the app is in front and nothing runs (events just turned on).
     * A stream the server refused for good stays stopped.
     */
    fun reconsider() = synchronized(lock) { if (visible > 0 && !running && !halted) begin() }

    /** Closes the stream for good, whatever is visible (tests; production keeps it for the life of the process). */
    fun close() = synchronized(lock) { visible = 0; stopping?.invoke(); stopping = null; end() }

    /** The pairing changed: the open stream belongs to the old one, so it is closed and, in front, opened again. */
    fun restart() = synchronized(lock) {
        end()
        backoff = MIN_BACKOFF_MS; resumeAt = 0L
        if (visible > 0) begin()
    }

    private fun begin() {
        running = true
        val gen = ++generation
        val wait = resumeAt - timer.now()
        if (wait <= 0) reader.execute { attempt(gen) }
        else retry = timer.after(wait) { synchronized(lock) { retry = null }; reader.execute { attempt(gen) } }
    }

    private fun end() {
        generation++
        running = false
        halted = false
        retry?.invoke(); retry = null
        current?.let { runCatching { it.close() } }
        current = null
    }

    private fun attempt(gen: Long) {
        if (synchronized(lock) { gen != generation }) return
        val api = try { connect() } catch (_: Exception) { null }
        if (api == null) { synchronized(lock) { if (gen == generation) running = false }; return }
        var opened: Long? = null
        val wait: Long? = try {
            val stream = api.events()
            synchronized(lock) {
                if (gen != generation) { runCatching { stream.close() }; return }
                current = stream
            }
            opened = timer.now()
            try {
                while (true) {
                    val event = stream.next() ?: break
                    // A stream closed on purpose may still hand over a frame it had read: it asks for nothing.
                    if (synchronized(lock) { gen != generation }) return
                    if (event == "changed") signal()
                }
            } finally {
                synchronized(lock) { if (current === stream) current = null }
                runCatching { stream.close() }
            }
            if (healthy(opened)) null else BACKOFF
        } catch (error: ApiException) {
            when {
                error.status == 401 || error.code == "node_mismatch" -> return stop(gen, error.code, true)
                error.retryable -> (error.retryAfterSeconds ?: 0).coerceAtMost(MAX_RETRY_AFTER_S) * 1000
                else -> return stop(gen, error.code, false)
            }
        } catch (_: PinMismatchException) { return stop(gen, "pin_mismatch", true)
        } catch (_: UnsupportedOperationException) { return stop(gen, null, false)
        } catch (_: Exception) { BACKOFF }
        synchronized(lock) {
            // A stream closed on purpose ends with an error too: it belongs to an old generation and changes nothing.
            if (gen != generation) return
            val delay = if (wait == null) { backoff = MIN_BACKOFF_MS; 0L } else maxOf(grow(opened), wait)
            resumeAt = timer.now() + delay
            if (delay == 0L) reader.execute { attempt(gen) }
            else retry = timer.after(delay) { synchronized(lock) { retry = null }; reader.execute { attempt(gen) } }
        }
    }

    private fun healthy(opened: Long?): Boolean = opened != null && timer.now() - opened >= HEALTHY_MS

    /** The backoff wait before the next try (call under [lock]); a stream that ran for a while starts it over. */
    private fun grow(opened: Long?): Long {
        if (healthy(opened)) backoff = MIN_BACKOFF_MS
        return backoff.also { backoff = minOf(it * 2, MAX_BACKOFF_MS) }
    }

    private fun stop(gen: Long, code: String?, repair: Boolean) {
        val mine = synchronized(lock) { (gen == generation).also { if (it) { running = false; halted = true } } }
        if (mine && code != null) refused(code, repair)
    }

    private fun signal() = synchronized(lock) {
        if (kick == null) kick = timer.after(COALESCE_MS) {
            synchronized(lock) { kick = null }
            changed()
        }
    }

    companion object {
        const val MIN_BACKOFF_MS = 2_000L
        const val MAX_BACKOFF_MS = 60_000L
        /** A stream that stayed open this long was healthy: its normal end reconnects at once. */
        const val HEALTHY_MS = 30_000L
        /** How long the stream outlives the last visible screen (rotation, a recreated activity). */
        const val GRACE_MS = 5_000L
        /** Signals within this time start one sync. */
        const val COALESCE_MS = 500L
        const val MAX_RETRY_AFTER_S = 600L
        /** A retryable outcome with no wait of its own: only the backoff applies. */
        private const val BACKOFF = 0L

        /**
         * Each attempt reads on a new daemon thread and another thread runs the waits. A stream being closed (its socket
         * may take until the read timeout to let go) never holds up the next one; the generation number keeps the old
         * one from acting, and attempts of one generation follow each other, so there is still only one live stream.
         */
        fun threads(): Pair<StreamTimer, Executor> {
            fun daemon(name: String) = java.util.concurrent.ThreadFactory { Thread(it, name).apply { isDaemon = true } }
            val scheduler: ScheduledExecutorService = Executors.newSingleThreadScheduledExecutor(daemon("weaver-events-timer"))
            val timer = object : StreamTimer {
                override fun now() = System.nanoTime() / 1_000_000
                override fun after(delayMs: Long, task: () -> Unit): () -> Unit {
                    val future = scheduler.schedule(task, delayMs, TimeUnit.MILLISECONDS)
                    return { future.cancel(false) }
                }
            }
            val readers = daemon("weaver-events")
            return timer to Executor { readers.newThread(it).start() }
        }
    }
}
