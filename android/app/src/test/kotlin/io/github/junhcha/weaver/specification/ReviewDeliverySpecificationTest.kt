/**
 * A temporary server failure cannot discard a person's approval. The real journal and spool retain
 * the immutable verdict across worker runs, retry the same revision and body, and retire the queue
 * only when the server's operation reaches applied.
 */
package io.github.junhcha.weaver.specification

import android.content.Context
import androidx.test.core.app.ApplicationProvider
import androidx.work.ListenableWorker
import io.github.junhcha.weaver.review.ReviewRuntime
import io.github.junhcha.weaver.review.ReviewStatus
import io.github.junhcha.weaver.transport.Fx
import io.github.junhcha.weaver.transport.TransportRuntime
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class ReviewDeliverySpecificationTest {
    @Test fun approvalSurvives503AndIsRetiredOnlyAfterApplication() {
        val context = ApplicationProvider.getApplicationContext<Context>()
        MobileWorld(context, ReviewScenario.pendingWithUnreadablePackage()).use { world ->
            world.pairForReviews()
            world.synchronize()
            MobileWorld.io { ReviewRuntime.submit(context, ReviewRuntime.open(context, Fx.pkg), Fx.verdict) }
            world.server.failWith("/verdict", "errors.whois_unavailable")
            assertEquals(ListenableWorker.Result.retry(), world.synchronize())
            assertEquals(Fx.verdict, MobileWorld.io { ReviewRuntime.records(context).single().verdict })
            assertEquals(1, MobileWorld.io { TransportRuntime.queue(context).verdicts })
            world.server.clearFailures()
            world.synchronize()
            assertEquals(ReviewStatus.SENT, MobileWorld.io { ReviewRuntime.records(context).single().status })
            assertEquals(1, MobileWorld.io { TransportRuntime.queue(context).verdicts })
            world.synchronize()
            assertEquals(ReviewStatus.APPLIED, MobileWorld.io { ReviewRuntime.records(context).single().status })
            assertEquals(0, MobileWorld.io { TransportRuntime.queue(context).verdicts })
            val attempts = world.server.recordedRequests().filter { it.method == "PUT" && it.path.endsWith("/verdict") }
            assertEquals(2, attempts.size)
            assertEquals(attempts.first().body, attempts.last().body)
        }
    }
}
