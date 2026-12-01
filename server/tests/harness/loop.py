"""Feed the resident loop through the phone API's own services, without HTTP.

``capture``, ``decide`` and ``report`` call the functions the capture, verdict
and Action result handlers call (``CaptureService``, ``ReviewService.submit``,
``mobile.actions.submit_result``), so they accept and journal exactly what the
API would; the loop's own mobile task then applies them. ``start`` gives the runtime and its
verdict retries one test clock, and ``step`` advances it past every backoff and
task interval before one pass.
"""

import asyncio
import hashlib
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from weaver.action import ActionDispatch, ActionOutbox
from weaver.archive import ArchiveStore
from weaver.config import ServerConfig, load_config
from weaver.db.database import Database
from weaver.fabric import FabricStore
from weaver.loom.summary_state import SummaryState
from weaver.mobile.actions import submit_result
from weaver.mobile.captures import CaptureService
from weaver.mobile.reviews import ReviewService, etag
from weaver.mobile.store import Device, MobileStore
from weaver.runtime.assemble import Plugins, build_runtime
from weaver.runtime.loop import Runtime
from weaver.schema import ActionResult, Manifest, ReviewPackage, Source, Verdict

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


def start(config: ServerConfig, database: Database, plugins: Plugins) -> Runtime[Any]:
    runtime = build_runtime(config, database=database, plugins=plugins)
    now = [1000.0]
    runtime.now = now  # type: ignore[attr-defined]
    runtime.clock = lambda: now[0]
    for task in runtime.maintenance:
        if task.name == "mobile":
            task.run.__self__.applier.ingest._clock = lambda: now[0]  # type: ignore[attr-defined]
    return runtime


def step(runtime: Runtime[Any], seconds: float = 10000) -> None:
    runtime.now[0] += seconds  # type: ignore[attr-defined]
    runtime._tick(threading.Event())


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
    store = MobileStore(database)
    service = CaptureService(
        archive,
        store,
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
    operation = submit_result(
        MobileStore(database),
        ActionDispatch(ActionOutbox(database), FabricStore(database)),
        device(database, "action").device_id,
        result.action_id,
        result.model_dump_json().encode(),
    )
    return operation.operation_id
