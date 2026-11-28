"""LLM availability gate and the runtime's error markers."""

from collections.abc import Callable
from dataclasses import dataclass

from weaver.llm.errors import (
    InsufficientCredit,
    LlmError,
    LlmInterrupted,
    RateLimited,
    UsageLimited,
)

Interrupted = LlmInterrupted

_LIMIT_REASONS = (InsufficientCredit.code, RateLimited.code, UsageLimited.code)


@dataclass(frozen=True)
class LlmStatus:
    available: bool
    reason: str


class LlmGate:
    """Current LLM availability; disabled on auth/budget errors, re-probed."""

    def __init__(self, probe: Callable[[], LlmStatus]) -> None:
        self._probe = probe
        self.status = probe()
        # What real calls reported, including errors a caller swallowed.
        self.successes = 0
        self.limits = 0
        self.last_limit = ""

    @property
    def available(self) -> bool:
        return self.status.available

    def disable(self, reason: str) -> None:
        if (
            reason == LlmUnavailable.code
            and not self.available
            and self.status.reason in _LIMIT_REASONS
        ):
            return  # a later refused call must not hide why the gate is off
        self.status = LlmStatus(False, reason)

    def note_success(self) -> None:
        self.successes += 1

    def note_limit(self, reason: str) -> None:
        self.limits += 1
        self.last_limit = reason

    def refresh(self) -> LlmStatus:
        self.status = self._probe()
        return self.status


class LlmUnavailable(LlmError):
    code = "llm_unavailable"
