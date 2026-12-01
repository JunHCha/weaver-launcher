"""Drive the worker, scheduler and LegacyTick of one database by hand.

``capture``, ``decide`` and ``report`` call the functions the capture, verdict
and Action result handlers call (``CaptureService``, ``ReviewService.submit``,
``mobile.actions.report_result``), so they accept exactly what the API would:
a capture registers its ``source.interpret`` job in its own unit, an Action
result is applied at once, a verdict by ``LegacyTick``'s mobile task.
``start`` assembles the worker process as ``weaver worker`` does (and runs its
start-up repair) with one test clock for ``LegacyTick`` and the verdict
retries; ``step`` advances that clock past every backoff and task interval,
then runs one scheduler tick, the worker until no job is ready, and one
``LegacyTick`` pass, all on the calling thread. Job backoffs follow the
database clock, which only the test moves.
"""

import asyncio
import hashlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from weaver.archive import ArchiveStore
from weaver.config import ServerConfig, load_config
from weaver.db.database import Database
from weaver.jobs.queue import Job
from weaver.jobs.scheduler import Scheduler
from weaver.jobs.service import build_scheduler, build_worker_process
from weaver.jobs.worker import Worker
from weaver.loom.summary_state import SummaryState
from weaver.mobile.actions import report_result
from weaver.mobile.captures import CaptureService
from weaver.mobile.reviews import ReviewService, etag
from weaver.mobile.store import Device, MobileStore
from weaver.runtime.ledger import RuntimeLedger
from weaver.schema import ActionResult, Manifest, ReviewPackage, Source, Verdict
from weaver.work.assemble import Plugins, Services
from weaver.work.legacy import LegacyTick

MAX_JOBS_PER_STEP = 500


@dataclass
class Server:
    """One worker process (with its LegacyTick) and the scheduler."""

    database: Database
    worker: Worker
    services: Services
    scheduler: Scheduler
    now: list[float] = field(default_factory=lambda: [1000.0])
    ran: list[Job] = field(default_factory=list)

    @property
    def legacy(self) -> LegacyTick:
        return self.services.legacy

    @property
    def ledger(self) -> RuntimeLedger:
        return RuntimeLedger(self.database)

    @property
    def archive(self) -> ArchiveStore:
        return self.services.archive

    def drain(self) -> list[Job]:
        """Run ready jobs until none is left; the jobs run."""
        ran = []
        for _ in range(MAX_JOBS_PER_STEP):
            job = self.worker.run_once()
            if job is None:
                self.ran.extend(ran)
                return ran
            ran.append(job)
        raise AssertionError("the worker never ran out of ready jobs")

    def tick(self) -> list[Job]:
        """One scheduler tick, the worker until idle, one LegacyTick pass."""
        self.scheduler.tick()
        ran = self.drain()
        self.legacy.tick()
        return ran


ROOTS = ("archive", "vault", "state", "log")


def write_config(directory: Path, extra: str = "") -> ServerConfig:
    """Roots under ``directory`` and the phone API bound to loopback."""
    path = directory / "server.toml"
    path.write_text(
        "\n".join(f'{key}_root = "{key}"' for key in ROOTS)
        + '\n[mobile]\nbind = "127.0.0.1"\n'
        + extra
    )
    return load_config(path, init_directories=True)


def start(
    config: ServerConfig,
    database: Database,
    plugins: Plugins,
    environ: dict[str, str] | None = None,
) -> Server:
    process = build_worker_process(
        database, config, plugins=plugins, environ=environ or {}
    )
    scheduler = build_scheduler(database, config)
    scheduler.register()
    server = Server(database, process.worker, process.services, scheduler)
    now = server.now
    server.legacy.clock = lambda: now[0]
    if process.services.ingest is not None:
        process.services.ingest._clock = lambda: now[0]
    process.services.start()
    return server


def step(server: Server, seconds: float = 10000) -> list[Job]:
    server.now[0] += seconds
    return server.tick()


def manifest(capture_id: str, body: bytes, **changes: Any) -> Manifest:
    data: dict[str, Any] = {
        "schema_version": 1,
        "capture_id": capture_id,
        "kind": "text",
        "channel": "share_text",
        "captured_at": "2026-01-01T00:00:00Z",
        "occurred_at": None,
        "payload": capture_id + ".txt",
        "sha256": hashlib.sha256(body).hexdigest(),
        "size": len(body),
        "hints": {"counterpart": None},
    }
    data.update(changes)
    return Manifest.model_validate(data)


def device(database: Database, scope: str) -> Device:
    """One paired phone with every scope (the Action executor)."""
    store = MobileStore(database)
    for paired in store.devices():
        if paired.active and scope in paired.scopes:
            return paired
    paired, _ = store.create_device(
        "phone",
        "nPHONE",
        frozenset({"read", "capture", "review", "edit", "action"}),
        executor=True,
    )
    return paired


def capture(
    config: ServerConfig, database: Database, received: Manifest, body: bytes
) -> Source:
    """Upload the payload, then the manifest, as ``PUT /captures/{id}/…`` do."""
    archive = ArchiveStore.from_config(database, config)
    service = CaptureService(
        database,
        archive,
        config.state_root / "mobile" / "staging",
        max_payload_bytes=config.mobile.max_payload_bytes,
        staging_days=config.mobile.staging_days,
    )

    async def chunks() -> AsyncIterator[bytes]:
        yield body

    asyncio.run(
        service.put_payload(
            received.capture_id,
            device(database, "capture").device_id,
            len(body),
            received.sha256,
            chunks(),
        )
    )
    _, receipt = service.put_manifest(
        received.capture_id, received.model_dump_json().encode()
    )
    return archive.get(receipt.source_id)


def decide(
    config: ServerConfig,
    database: Database,
    package: ReviewPackage,
    action: str = "approve",
) -> str:
    """Submit the phone's verdict as ``PUT …/verdict`` does; returns the operation ID."""
    reviews = ReviewService(
        SummaryState(database, config.state_root, spinner=None), MobileStore(database)
    )
    current = reviews.package(package.package_id, package.revision)
    verdict = Verdict(
        schema_version=2,
        package_id=package.package_id,
        revision=package.revision,
        action=action,  # type: ignore[arg-type]
        answers=[],
        edited_body=None,
        feedback=None,
    )
    operation, _ = reviews.submit(
        device(database, "review").device_id,
        package.package_id,
        package.revision,
        etag(current),
        verdict.model_dump_json().encode(),
    )
    return operation.operation_id


def operation_state(database: Database, operation_id: str) -> str:
    operation = MobileStore(database).operation(operation_id)
    assert operation is not None
    return operation.status


def open_packages(config: ServerConfig, database: Database) -> list[ReviewPackage]:
    """The reviews the phone lists as waiting (``GET /reviews``)."""
    return SummaryState(database, config.state_root, spinner=None).open_packages()


def report(database: Database, result: ActionResult) -> str:
    """Report the executor's result as ``PUT /actions/{id}/result`` does."""
    operation = report_result(
        database,
        device(database, "action").device_id,
        result.action_id,
        result.model_dump_json().encode(),
    )
    return operation.operation_id
