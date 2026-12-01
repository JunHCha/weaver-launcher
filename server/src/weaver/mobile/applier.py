"""Finish journaled phone verdicts inside the resident runtime.

HTTP only commits the durable inbox row and answers 202. This worker applies
each verdict through the decision journal (``VerdictIngest``), so a request
delivered twice changes the domain once. ``applied`` is recorded only after
the domain confirms it. Action results are applied inside their request
(``weaver.mobile.actions``).
"""

import logging

from weaver.schema import Verdict

from .store import MobileStore, Operation
from .verdicts import VerdictIngest, VerdictNotApplied

logger = logging.getLogger("weaver.mobile")
# Codes that normally clear on their own; the operation stays applying.
_RETRYABLE = {
    "apply_waiting",
    "apply_backoff",
    "apply_failed",
    "apply_unconfirmed",
    "store_failed",
}
_STALE = {"stale_rev"}


class MobileApplier:
    def __init__(self, store: MobileStore, ingest: VerdictIngest) -> None:
        self.store = store
        self.ingest = ingest

    def recover(self) -> int:
        """A restart retries stopped verdicts."""
        count = 0
        self.ingest.forget_failures()
        for op in self.store.stopped():
            self.store.update_operation(op.operation_id, "queued")
            count += 1
        return count

    def run(self) -> None:
        for op in self.store.pending("verdict"):
            self._verdict(op)

    def _verdict(self, op: Operation) -> None:
        if op.payload is None:
            self.store.update_operation(op.operation_id, "failed", error="payload_lost")
            return
        try:
            self.ingest.apply(op.operation_id, Verdict.model_validate_json(op.payload))
        except VerdictNotApplied as error:
            code = error.code
            if code in _RETRYABLE:
                self.store.update_operation(op.operation_id, "applying", error=code)
            elif code in _STALE:
                self.store.update_operation(
                    op.operation_id, "stale", error=code, drop_payload=True
                )
            else:
                self.store.update_operation(op.operation_id, "failed", error=code)
            logger.info("mobile verdict %s: %s", op.operation_id, code)
            return
        self.store.update_operation(op.operation_id, "applied", drop_payload=True)
