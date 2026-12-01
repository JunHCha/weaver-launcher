"""What a stored capture starts, inside the capture's own Unit of Work.

The manifest request indexes the capture and, in the same unit, records the
``collect`` stage, registers ``source.interpret`` for a Source that is neither
final nor already queued (a capture sent again, or a second capture of the
same body, registers nothing new) and creates or updates the phone's progress
item (its capture hosts). The worker starts interpreting at its next poll,
without waiting for any tick. The unit must hold ``COLLECT_LOCKS``.
"""

from weaver.archive import ArchiveIndex
from weaver.db.database import UnitOfWork
from weaver.events.topics import SOURCE_COLLECTED as SOURCE_COLLECTED
from weaver.fabric import FabricStore
from weaver.loom.summary_state import SummaryJournal
from weaver.runtime.progress import PipelineJournal, PipelinePublisher
from weaver.schema import Source
from weaver.tracking.stages import StageRuns

from .sources import enqueue_interpret, needs_processing

COLLECT_LOCKS = ("pipeline",)


def record_collected(
    uow: UnitOfWork, source: Source, *, failure_limit: int = 5
) -> int | None:
    """Record the stored capture; the ``source.interpret`` job ID, if new."""
    progress = PipelinePublisher(
        PipelineJournal(uow, failure_limit=failure_limit),
        ArchiveIndex(uow),
        SummaryJournal(uow),
        FabricStore(uow),
    )
    progress.begin(source)  # an observation: its failure never fails the capture
    sid = source.source_id
    if not needs_processing(uow, sid):
        return None
    stages = StageRuns(uow)
    stages.start(sid, "collect")
    stages.done(sid, "collect")
    job_id = enqueue_interpret(uow, sid, source.channel)
    uow.publish(SOURCE_COLLECTED, subject_id=sid)
    return job_id
