"""Outbox topic names and the payload each one carries.

An event says *what changed*, never *what it now is*: ``subject_id`` and the
payload carry identifiers and small state codes only, and a screen that
receives one reads the affected view again (``/api/pipeline/*`` for the
dashboard, ``/mobile/v1/changes`` for the phone). Bodies, titles and failure
texts are never published; ``weaver.events.sse.public_payload`` turns any
failure field into an ``error_type`` as a last guard. A subscriber that
missed events (a ``truncated`` notice, a reconnect) reloads everything.

| Topic | ``subject_id`` | Payload |
|---|---|---|
| ``source.collected`` | source_id | ``{}`` |
| ``source.interpreted`` | source_id | ``{}`` |
| ``review.created`` | package_id | ``ReviewPayload`` |
| ``review.decided`` | package_id | ``VerdictPayload`` |
| ``review.applied`` | package_id | ``VerdictPayload`` |
| ``stage.changed`` | source_id | ``StageChangedPayload`` |
| ``llm.gate`` | ``None`` | ``GatePayload`` |
| ``job.exhaustion_unhandled`` | job id | ``ExhaustionPayload`` |

Published today: ``source.collected`` (``weaver.work.collect``),
``source.interpreted`` and ``review.created`` (``weaver.work.sources``),
``review.decided`` and ``review.applied`` (``weaver.work.reviews``) and
``job.exhaustion_unhandled`` (``weaver.jobs.worker``). The rest are named
here so the dashboard can listen for them, but **nothing publishes them yet**
(``NOT_YET_PUBLISHED``): ``stage.changed`` is to be published by every
``pipeline_stage_run`` transition in the same Unit of Work (then a dashboard
needs no other topic to follow stages) and ``llm.gate`` when the gate opens
or closes. Until then the dashboard sees those changes only through the
other topics and its reloads. Subscribers may already name them (the phone
stream lists ``stage.changed``); a test fails once code *publishes* one, so
this list is shortened in the same change.

The web UI keeps its own copy of ``TOPICS`` (``web/src/lib/pipeline.ts``); a
generated ``web/src/test/fixtures/pipeline/topics.json`` ties the two.
"""

from typing import Final, Literal, TypedDict

from weaver.tracking.llm import GateState
from weaver.tracking.stages import Stage, StageState

SOURCE_COLLECTED: Final = "source.collected"
SOURCE_INTERPRETED: Final = "source.interpreted"
REVIEW_CREATED: Final = "review.created"
REVIEW_DECIDED: Final = "review.decided"
REVIEW_APPLIED: Final = "review.applied"
STAGE_CHANGED: Final = "stage.changed"
LLM_GATE: Final = "llm.gate"
JOB_EXHAUSTION_UNHANDLED: Final = "job.exhaustion_unhandled"

Topic = Literal[
    "source.collected",
    "source.interpreted",
    "review.created",
    "review.decided",
    "review.applied",
    "stage.changed",
    "llm.gate",
    "job.exhaustion_unhandled",
]
TOPICS: Final[tuple[Topic, ...]] = (
    SOURCE_COLLECTED,
    SOURCE_INTERPRETED,
    REVIEW_CREATED,
    REVIEW_DECIDED,
    REVIEW_APPLIED,
    STAGE_CHANGED,
    LLM_GATE,
    JOB_EXHAUSTION_UNHANDLED,
)

#: Topics no server code publishes yet (see the module docstring).
NOT_YET_PUBLISHED: Final[frozenset[Topic]] = frozenset({STAGE_CHANGED, LLM_GATE})


class EmptyPayload(TypedDict):
    """``source.collected``, ``source.interpreted``: the subject says it all."""


class ReviewPayload(TypedDict):
    """``review.created``: the new review revision (subject: package_id)."""

    source_id: str
    revision: int


class VerdictPayload(TypedDict):
    """``review.decided``, ``review.applied``: the revision a verdict was taken
    in or applied for, and its action (subject: package_id)."""

    source_id: str
    revision: int
    action: Literal["approve", "edit", "reject"]


class StageChangedPayload(TypedDict):
    """``stage.changed``: the attempt's new state (subject: source_id)."""

    stage: Stage
    state: StageState
    attempt: int


class GatePayload(TypedDict):
    """``llm.gate``: the gate opened or closed (no subject)."""

    state: GateState


class ExhaustionPayload(TypedDict):
    """``job.exhaustion_unhandled`` as stored (subject: job id). ``error`` is a
    failure text: the SSE stream replaces it with ``error_type``."""

    kind: str
    error: str


#: The payload type of each topic, for tests and documentation.
PAYLOADS: Final[dict[Topic, type]] = {
    SOURCE_COLLECTED: EmptyPayload,
    SOURCE_INTERPRETED: EmptyPayload,
    REVIEW_CREATED: ReviewPayload,
    REVIEW_DECIDED: VerdictPayload,
    REVIEW_APPLIED: VerdictPayload,
    STAGE_CHANGED: StageChangedPayload,
    LLM_GATE: GatePayload,
    JOB_EXHAUSTION_UNHANDLED: ExhaustionPayload,
}
