"""The one place an LLM call is decided, and the gate's recovery (ADR-046/054).

Every LLM call of the worker process (Source work, the Wiki and approvals of
``LegacyTick``) goes through one ``GatedLlm``. Just before the call it:

1. prepares the input under the LLM policy (``PolicyBlocked`` wins over a
   closed gate: a refused Source is held for the policy, never for the gate);
2. reads ``llm_gate``: while it is closed nothing is called
   (``LlmUnavailable``). Claims read the gate without a lock, so a job taken
   just before the gate closed is stopped here;
3. takes the process LLM mutex, so the ``llm`` lane and ``LegacyTick`` never
   call at the same time (the subscription CLI is one call at a time), and
   reads the gate again;
4. calls, and classifies a failure: an authentication or budget error closes
   the gate for ``LLM_RECHECK_SECONDS``, missing credit or an exhausted
   allowance (the daily cap included) for ``CREDIT_RECHECK_SECONDS``, and a
   subscription CLI rate limit for 5 minutes doubling up to an hour, the
   doubling counted from ``llm_call`` (rate limits since the last success), so
   a restart keeps the step and a success resets it.

The daily cap and the timeout allowance stay in ``Ledger``/``LlmCalls`` (slot
and record in one ``llm_ledger`` transaction); the gate never counts calls.

Recovery: ``gate_watcher`` registers ``llm.gate_probe`` once ``resume_at``
passed (the scheduler runs it every tick and the worker's supervising loop
every ``WATCH_SECONDS``, so either process alone reopens the gate); the probe
(``llm_status``: configuration and login only, no model call) reopens the
gate, which requeues only the jobs held for it, or closes it again for
another minute. A worker start runs the same probe at once
(a restart retries immediately, as the old loop did).
"""

import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from pydantic import BaseModel

from weaver.config import LlmConfig
from weaver.db.database import Database, UnitOfWork
from weaver.jobs.queue import Job
from weaver.jobs.worker import Commit, Handler
from weaver.llm.cli import cli_status
from weaver.llm.codex import codex_status
from weaver.llm.errors import (
    AuthenticationError,
    BudgetExceeded,
    InsufficientCredit,
    LlmError,
    RateLimited,
    UsageLimited,
)
from weaver.llm.keys import KeyUnavailable, resolve_api_key
from weaver.llm.ledger import CallInsideTransaction
from weaver.llm.policy import LlmPolicy
from weaver.llm.types import LlmClient
from weaver.tracking.llm import LlmCalls, LlmGate

logger = logging.getLogger("weaver.runtime")

LLM_RECHECK_SECONDS = 60.0
CREDIT_RECHECK_SECONDS = 3600.0
RATE_RECHECK_SECONDS = 300.0
RATE_MAX_RECHECK_SECONDS = 3600.0
SUBSCRIPTION_BACKENDS = frozenset({"claude_cli", "codex_cli"})
GATE_PROBE = "llm.gate_probe"


@dataclass(frozen=True)
class LlmStatus:
    available: bool
    reason: str


class LlmUnavailable(LlmError):
    """The gate is closed (or no backend is configured): nothing was called."""

    code = "llm_unavailable"


def llm_status(config: LlmConfig, environ: Mapping[str, str]) -> LlmStatus:
    """Never reveals the key or its path, only why it is unusable."""
    if config.backend == "none":
        return LlmStatus(False, "backend_none")
    if config.backend == "codex_cli":
        status = codex_status(config, environ)
        return LlmStatus(status.available, status.reason)
    if config.backend == "claude_cli":
        status = cli_status(config, environ)
        return LlmStatus(status.available, status.reason)
    if config.backend != "anthropic":
        return LlmStatus(False, "backend_unsupported")
    try:
        resolve_api_key(config, environ)
    except KeyUnavailable as error:
        return LlmStatus(False, error.reason)
    return LlmStatus(True, "configured")


def rate_backoff(failures: int) -> float:
    """Seconds a rate limit closes the gate after ``failures`` in a row."""
    return min(
        RATE_RECHECK_SECONDS * 2.0 ** min(max(failures - 1, 0), 4),
        RATE_MAX_RECHECK_SECONDS,
    )


def resume_delay(
    error: BaseException, *, subscription: bool, rate_limits: Callable[[], int]
) -> float | None:
    """How long ``error`` closes the gate, or None when it does not."""
    if isinstance(error, InsufficientCredit | UsageLimited):
        return CREDIT_RECHECK_SECONDS
    if isinstance(error, AuthenticationError | BudgetExceeded):
        return LLM_RECHECK_SECONDS
    if isinstance(error, RateLimited) and subscription:
        return rate_backoff(rate_limits())
    return None


def gate_is_open(database: Database) -> bool:
    if database.in_unit_of_work():
        raise CallInsideTransaction()
    with database.connection() as conn:
        row = conn.execute("SELECT state FROM llm_gate").fetchone()
    return row is None or row["state"] == "open"


def close_gate(database: Database, reason: str, delay: float) -> None:
    """Close the gate until ``delay`` seconds from now (its own unit)."""
    with database.uow() as uow:
        LlmGate(uow.conn, uow.clock).close(
            reason, resume_at=uow.clock() + timedelta(seconds=delay)
        )
    logger.warning("llm disabled: %s (recheck in %.0fs)", reason, delay)


class GatedLlm:
    """``LlmClient`` that decides every call at one place (module docstring)."""

    def __init__(
        self,
        client: LlmClient | None,
        database: Database,
        *,
        backend: str,
        policy: LlmPolicy | None = None,
        mutex: threading.Lock | None = None,
    ) -> None:
        self.client = client
        self.database = database
        self.backend = backend
        self.policy = policy
        self.mutex = mutex or threading.Lock()
        self.model = getattr(client, "model", "unknown")

    @property
    def subscription(self) -> bool:
        return self.backend in SUBSCRIPTION_BACKENDS

    def generate_json[T: BaseModel](
        self, task: str, system: str, user: str, schema: type[T]
    ) -> T:
        result: T = self._call(
            lambda client, s, u: client.generate_json(task, s, u, schema),
            system,
            user,
        )
        return result

    def generate_text(self, task: str, system: str, user: str) -> str:
        result: str = self._call(
            lambda client, s, u: client.generate_text(task, s, u), system, user
        )
        return result

    def gate_open(self) -> bool:
        return gate_is_open(self.database)

    def _call(
        self, call: Callable[[LlmClient, str, str], Any], system: str, user: str
    ) -> Any:
        if self.policy is not None:
            prepared = self.policy.prepare(system, user)
            system, user = prepared.system, prepared.user
        client = self.client
        if client is None or not self.gate_open():
            raise LlmUnavailable()
        with self.mutex:
            if not self.gate_open():
                raise LlmUnavailable()
            try:
                return call(client, system, user)
            except LlmError as error:
                self.observe(error)
                raise

    def observe(self, error: BaseException) -> None:
        """Close the gate when ``error`` says the LLM cannot be used for now."""
        try:
            delay = resume_delay(
                error, subscription=self.subscription, rate_limits=self._rate_limits
            )
            if delay is not None:
                close_gate(self.database, error_code(error), delay)
        except Exception as failure:
            # The call's own error still reaches the caller; a later call
            # closes the gate again.
            logger.error("llm gate update failed: %s", type(failure).__name__)

    def _rate_limits(self) -> int:
        with self.database.connection() as conn:
            return LlmCalls(conn).rate_limits_since_success()


def error_code(error: BaseException) -> str:
    return str(getattr(error, "code", type(error).__name__))


# --- recovery ----------------------------------------------------------------------


def gate_watcher(uow: UnitOfWork) -> list[int]:
    """Scheduler watcher: register ``llm.gate_probe`` once ``resume_at`` passed."""
    row = uow.conn.execute("SELECT state, resume_at FROM llm_gate").fetchone()
    if row is None or row["state"] != "closed":
        return []
    if row["resume_at"] is not None and row["resume_at"] > uow.clock():
        return []
    return [uow.jobs.enqueue(GATE_PROBE, dedupe_key=GATE_PROBE).id]


def settle_probe(uow: UnitOfWork, status: LlmStatus, *, startup: bool = False) -> None:
    """Apply a probe result to the gate (reopen, or close for another minute).

    Only a gate whose ``resume_at`` passed is touched, unless ``startup``: a
    worker start applies the probe at once, as a restart of the old loop did.
    """
    row = uow.conn.execute(
        "SELECT state, resume_at FROM llm_gate FOR UPDATE"
    ).fetchone()
    if row is None:
        return
    now = uow.clock()
    due = startup or row["resume_at"] is None or row["resume_at"] <= now
    gate = LlmGate(uow.conn, uow.clock)
    if status.available:
        if row["state"] == "closed" and due:
            resumed = gate.reopen()
            logger.info("llm available again; resumed %d held jobs", resumed)
        return
    if row["state"] == "open" or due:
        gate.close(
            status.reason, resume_at=now + timedelta(seconds=LLM_RECHECK_SECONDS)
        )
        logger.warning("llm stage skipped: %s", status.reason)


def gate_probe(probe: Callable[[], LlmStatus]) -> Handler:
    """``llm.gate_probe``: probe outside any transaction, settle in the commit."""

    def handle(job: Job) -> Commit:
        status = probe()

        def commit(uow: UnitOfWork) -> None:
            settle_probe(uow, status)

        return commit

    return handle
