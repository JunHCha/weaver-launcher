"""``LegacyTick``: the old loop's maintenance, on one worker thread (temporary).

TEMPORARY: PR-6 replaces everything here with jobs (``review.apply``,
``wiki.compile``, ``action.derive``, ``alert.detect``, ``alert.retention``)
and deletes this module, together with ``MobileApplier``, ``ReviewAdapter``,
``ObservationPublisher`` and the ``summary.lock``/``wiki-*.lock`` file locks.

Until then the worker process runs one ``LegacyTick`` thread (the worker's
database lock keeps it to one per database) doing what the removed 5-second
loop did after processing Sources, with the same intervals, order and error
handling:

1. ``ObservationPublisher.publish``: change alerts for newly approved
   schedules, then the phone's progress items recomputed for every Source
   (approval outcomes and linked Wiki pages); an error delays the next pass
   ``interval * 2^n`` (at most 300 s);
2. maintenance tasks, each on its own interval: ``wiki`` (``WikiJob``; skipped
   while the LLM gate is closed or the CLI's daily timeout allowance is used
   up; ``LlmTimeout`` backs off ``interval * 2^n`` up to an hour; a rate limit
   from an API backend closes the gate for 5 minutes doubling up to an hour,
   counted here as before; a success resets both), ``actions`` (``ActionJob``),
   ``mobile`` (``MobileRuntime``: phone verdicts through ``MobileApplier``,
   alert body retention) and ``action-results`` (results an older server
   journaled; this replaced the api process's retry thread).

Their LLM calls use the worker's ``GatedLlm``: the same gate, policy and LLM
mutex as the ``llm`` lane, so the two never call at the same time.
"""

import logging
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from weaver.alert.delivery import AlertDelivery
from weaver.alert.history import AlertBodyExpired
from weaver.llm.cli import cancel_cli_on_stop
from weaver.llm.errors import (
    AuthenticationError,
    BudgetExceeded,
    InsufficientCredit,
    LlmInterrupted,
    LlmTimeout,
    RateLimited,
    UsageLimited,
    WikiTimeoutBudgetExceeded,
)
from weaver.llm.policy import PolicyBlocked
from weaver.schema import Alert
from weaver.tracking.llm import call_context

from .gate import LlmUnavailable, rate_backoff

logger = logging.getLogger("weaver.runtime")

MAX_TICK_BACKOFF_SECONDS = 300.0
MAX_WIKI_BACKOFF_SECONDS = 3600.0
_LLM_OFF = (
    AuthenticationError,
    BudgetExceeded,
    InsufficientCredit,
    LlmUnavailable,
    UsageLimited,
)


@dataclass(frozen=True)
class MaintenanceTask:
    """Periodic work such as the Wiki compile; runs at once, then per interval."""

    name: str
    interval_seconds: float
    run: Callable[[], object]
    allowed: Callable[[], bool] | None = None


class Publisher(Protocol):
    def publish(self) -> None: ...


def staged_alert_publisher(delivery: AlertDelivery) -> Callable[[Alert], None]:
    """Stage once, then publish the staged body so retries never conflict."""

    def publish(alert: Alert) -> None:
        if alert.thread_id == "wiki-overwrite":
            try:
                merged = delivery.history.stage_wiki(alert)
            except AlertBodyExpired:
                # The same event was already delivered and its body aged out.
                return
            delivery.publish_alert(merged)
            delivery.history.projected(merged.alert_id)
            return
        try:
            staged = delivery.history.body(alert.alert_id)
        except AlertBodyExpired:
            staged = None
        if staged is None:
            # The basis is the page, not a Thread.
            delivery.history.stage(alert, alert.package_id)
        delivery.publish_alert(staged or alert)
        delivery.history.projected(alert.alert_id)

    return publish


class LegacyTick:
    """One pass every ``interval`` seconds until stopped (module docstring)."""

    def __init__(
        self,
        *,
        publisher: Publisher,
        tasks: Sequence[MaintenanceTask],
        gate_open: Callable[[], bool],
        close_gate: Callable[[str, float], None],
        subscription: bool,
        interval: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not interval > 0:
            raise ValueError("interval must be positive")
        self.publisher = publisher
        self.tasks = list(tasks)
        self.gate_open = gate_open
        self.close_gate = close_gate
        self.subscription = subscription
        self.interval = interval
        self.clock = clock
        self.consecutive_failures = 0
        self._last_run: dict[str, float] = {}
        self._wiki_rate_failures = 0
        self._wiki_timeout_failures = 0
        self._wiki_timeout_until = 0.0
        self._thread: threading.Thread | None = None

    # ---- thread -------------------------------------------------------------------

    def start(self, stop: threading.Event) -> threading.Thread:
        thread = threading.Thread(
            target=self.run, args=(stop,), name="weaver-legacy-tick", daemon=True
        )
        thread.start()
        self._thread = thread
        return thread

    def join(self, timeout: float | None = None) -> bool:
        """Wait for the thread; whether it ended."""
        if self._thread is None:
            return True
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def run(self, stop: threading.Event) -> None:
        try:
            while not stop.is_set():
                with cancel_cli_on_stop(stop):
                    delay = self.tick(stop)
                stop.wait(delay)
        except BaseException as error:
            # The thread ends here; the worker supervising it stops the process
            # (``Worker.supervise``) so the agent restarts it.
            logger.error("legacy tick died: %s", type(error).__name__)

    # ---- one pass -----------------------------------------------------------------

    def tick(self, stop: threading.Event | None = None) -> float:
        """One pass; the seconds until the next one."""
        try:
            self.publisher.publish()
            if stop is None or not stop.is_set():
                self._run_maintenance()
        except LlmInterrupted:
            return self.interval
        except Exception as error:
            self.consecutive_failures += 1
            delay = min(
                self.interval * 2.0**self.consecutive_failures,
                MAX_TICK_BACKOFF_SECONDS,
            )
            logger.error(
                "tick failed: %s (consecutive %d, next in %.0fs)",
                type(error).__name__,
                self.consecutive_failures,
                delay,
            )
            return delay
        self.consecutive_failures = 0
        return self.interval

    def _gate_open(self) -> bool:
        try:
            return self.gate_open()
        except Exception as error:
            logger.warning("llm gate read failed: %s", type(error).__name__)
            return False

    def _run_maintenance(self) -> None:
        now = self.clock()
        for task in self.tasks:
            wiki = task.name == "wiki"
            if wiki and not self._gate_open():
                continue
            if task.allowed is not None and not task.allowed():
                continue
            if wiki and now < self._wiki_timeout_until:
                continue
            last = self._last_run.get(task.name)
            if last is not None and now - last < task.interval_seconds:
                continue
            self._last_run[task.name] = now
            # Wiki is a pipeline stage; approvals name theirs (loom.summary_review).
            with call_context(stage="wiki" if wiki else None):
                try:
                    task.run()
                except LlmInterrupted:
                    return
                except LlmTimeout:
                    if wiki:
                        self._wiki_timeout_failures += 1
                        delay = min(
                            task.interval_seconds
                            * 2.0 ** min(self._wiki_timeout_failures, 20),
                            MAX_WIKI_BACKOFF_SECONDS,
                        )
                        self._wiki_timeout_until = self.clock() + delay
                        logger.warning("Wiki timeout; retry in %.0fs", delay)
                    else:
                        logger.warning("maintenance timeout")
                except PolicyBlocked:
                    logger.warning("maintenance waiting: %s policy_blocked", task.name)
                except WikiTimeoutBudgetExceeded:
                    pass  # The CLI guard logs once per day, before reserving a call.
                except (*_LLM_OFF, RateLimited) as error:
                    if wiki and isinstance(error, RateLimited):
                        self._wiki_rate_failures += 1
                        if not self.subscription:
                            # A subscription CLI rate limit closed the gate in
                            # GatedLlm (backoff counted from llm_call).
                            self.close_gate(
                                error.code, rate_backoff(self._wiki_rate_failures)
                            )
                    logger.warning("maintenance failed: %s %s", task.name, error.code)
                except Exception as error:
                    reason = (
                        " validation_failed" if isinstance(error, ValueError) else ""
                    )
                    logger.error(
                        "maintenance failed: %s %s%s",
                        task.name,
                        type(error).__name__,
                        reason,
                    )
                else:
                    if wiki:
                        self._wiki_rate_failures = 0
                        self._wiki_timeout_failures = 0
                        self._wiki_timeout_until = 0.0
