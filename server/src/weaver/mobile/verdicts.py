"""Apply journaled phone Verdicts once, with bounded, process-local retries.

The decision journal (``summary_review``) is the authority: a revision already
applied there is never applied again, whoever asks. Retry state lives only in
this process, so a restart after a code or configuration fix tries stopped
verdicts again.
"""

import hashlib
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from weaver.config import CourierSettings
from weaver.failures import failure_reason
from weaver.llm.policy import PolicyBlocked
from weaver.schema import Verdict

logger = logging.getLogger("weaver.mobile")
_SAFE_ID = re.compile(r"^[a-zA-Z0-9_-]+$")


class VerdictNotApplied(Exception):
    """The verdict cannot be applied now; only ``code`` is safe to log."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class PackageRevisions(Protocol):
    def latest_rev(self, package_id: str) -> int | None:
        """Return the latest durably recorded package revision, or None if unknown."""
        ...


class DecisionStore(Protocol):
    def is_applied(self, package_id: str, rev: int) -> bool:
        """Return whether the verdict for this revision was durably applied."""
        ...

    def apply(self, verdict: Verdict) -> None:
        """Apply one validated verdict; raise on failure."""
        ...


def _ask[**P, T](query: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """Run an injected store query; its failure is a retryable code."""
    try:
        return query(*args, **kwargs)
    except Exception as exc:
        # Only validated opaque IDs/revisions are supplied by these query ports.
        safe_args = tuple(
            a
            for a in args
            if isinstance(a, int) or (isinstance(a, str) and _SAFE_ID.fullmatch(a))
        )
        logger.warning("verdict query failed: %s %s", type(exc).__name__, safe_args)
        raise VerdictNotApplied("store_failed") from None


@dataclass
class ApplyFailure:
    verdict_digest: str
    error_digest: str
    attempts: int
    next_attempt: float


class VerdictIngest:
    """Verdict policy over the durable decision journal.

    This service owns no journal of its own. ``key`` (the phone operation)
    identifies a verdict's retry/backoff bookkeeping.
    """

    def __init__(
        self,
        revisions: PackageRevisions,
        decisions: DecisionStore,
        *,
        retry: CourierSettings | None = None,
        clock: Callable[[], float] = time.monotonic,
        can_apply: Callable[[], bool] | None = None,
        on_apply_stopped: Callable[[Verdict], None] | None = None,
    ) -> None:
        self._revisions = revisions
        self._decisions = decisions
        self._retry = retry or CourierSettings()
        self._clock = clock
        self._can_apply = can_apply
        self._on_apply_stopped = on_apply_stopped
        self._apply_failures: dict[str, ApplyFailure] = {}

    def apply(self, key: str, verdict: Verdict) -> str:
        """Apply one parsed verdict.

        Returns ``already`` when this revision was applied before, ``applied``
        after a confirmed application; otherwise raises ``VerdictNotApplied``
        (stale_rev, apply_waiting, apply_backoff, apply_stopped, ...).
        """
        self._validate(verdict)
        return self._apply_checked(key, verdict)

    def forget_failures(self) -> None:
        """Retry stopped verdicts, as a fresh process would."""
        self._apply_failures = {}

    def _validate(self, verdict: Verdict) -> None:
        """Loom's optional guard against a conflicting recorded decision."""
        validate = getattr(self._decisions, "validate_verdict", None)
        if validate is None:
            return
        try:
            validate(verdict)
        except VerdictNotApplied:
            raise
        except Exception as exc:
            logger.warning(
                "verdict recovery failed: %s reason=%s (%s, %s)",
                type(exc).__name__,
                failure_reason(exc),
                verdict.package_id,
                verdict.revision,
            )
            raise VerdictNotApplied("store_failed") from None

    def _apply_checked(self, key: str, verdict: Verdict) -> str:
        pid, rev = verdict.package_id, verdict.revision
        if _ask(self._decisions.is_applied, pid, rev):
            return "already"
        latest = _ask(self._revisions.latest_rev, pid)
        if latest is None:
            raise VerdictNotApplied("unknown_package")
        if rev < latest:
            raise VerdictNotApplied("stale_rev")
        if rev > latest:
            raise VerdictNotApplied("unknown_rev")
        if self._can_apply is not None and not self._can_apply():
            raise VerdictNotApplied("apply_waiting")
        digest = hashlib.sha256(verdict.model_dump_json().encode()).hexdigest()
        failure = self._apply_failures.get(key)
        if failure is not None and failure.verdict_digest != digest:
            self._apply_failures.pop(key)
            failure = None
        if failure is not None:
            if failure.attempts >= self._retry.max_attempts:
                if self._on_apply_stopped is not None:
                    self._on_apply_stopped(verdict)
                raise VerdictNotApplied("apply_stopped")
            if self._clock() < failure.next_attempt:
                raise VerdictNotApplied("apply_backoff")
        try:
            self._decisions.apply(verdict)
            if not _ask(self._decisions.is_applied, pid, rev):
                raise VerdictNotApplied("apply_unconfirmed")
        except PolicyBlocked:
            # A closed gate is a hold, not a failure: it must not consume the
            # retry budget and freeze the verdict as apply_stopped. The decision
            # stays queued and is applied once the gate opens or is resumed.
            logger.warning("verdict apply waiting: policy_blocked (%s, %s)", pid, rev)
            raise VerdictNotApplied("apply_waiting") from None
        except Exception as exc:
            logger.warning(
                "verdict apply failed: %s reason=%s (%s, %s)",
                type(exc).__name__,
                failure_reason(exc),
                pid,
                rev,
            )
            self._record_apply_failure(key, digest, exc)
            stopped = self._apply_failures[key].attempts >= self._retry.max_attempts
            if stopped and self._on_apply_stopped is not None:
                self._on_apply_stopped(verdict)
            code = (
                "apply_stopped"
                if stopped
                else exc.code
                if isinstance(exc, VerdictNotApplied)
                else "apply_failed"
            )
            raise VerdictNotApplied(code) from None
        self._apply_failures.pop(key, None)
        return "applied"

    def _record_apply_failure(
        self, key: str, verdict_digest: str, exc: Exception
    ) -> None:
        error_digest = hashlib.sha256(
            f"{type(exc).__module__}.{type(exc).__qualname__}:{exc}".encode()
        ).hexdigest()
        previous = self._apply_failures.get(key)
        attempts = (
            previous.attempts + 1
            if previous is not None and previous.error_digest == error_digest
            else 1
        )
        # Iterative multiplication avoids huge powers for user-supplied limits.
        delay = self._retry.backoff_seconds
        for _ in range(attempts - 1):
            delay = min(delay * 2, self._retry.max_backoff_seconds)
            if delay == self._retry.max_backoff_seconds:
                break
        self._apply_failures[key] = ApplyFailure(
            verdict_digest, error_digest, attempts, self._clock() + delay
        )
        if attempts == self._retry.max_attempts:
            logger.warning(
                "verdict apply retries stopped: %s after %s attempts; "
                "restart or submit a new verdict to retry",
                key,
                attempts,
            )
