"""Feed the resident loop the way the phone API does, without HTTP round trips.

``capture`` commits a staged body to the archive (what the manifest PUT does)
and ``decide`` journals a Verdict operation (what the verdict PUT does); the
loop's own mobile task then applies it. ``start`` gives the runtime and its
verdict retries one test clock, and ``step`` advances it past every backoff and
task interval before one pass.
"""

import hashlib
import threading
from pathlib import Path
from typing import Any

from weaver.archive import ArchiveStore
from weaver.config import ServerConfig, load_config
from weaver.db.database import Database
from weaver.loom.summary_state import SummaryState
from weaver.mobile.store import MobileStore, canonical, content_hash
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


def capture(
    config: ServerConfig, database: Database, received: Manifest, body: bytes
) -> Source:
    staged = config.state_root / received.payload
    staged.write_bytes(body)
    source = ArchiveStore.from_config(database, config).commit(received, staged)
    staged.unlink()
    return source


def decide(database: Database, package: ReviewPackage, action: str = "approve") -> str:
    """Journal the phone's verdict; returns the operation ID."""
    store = MobileStore(database)
    device = next(iter(store.devices()), None)
    if device is None:
        device, _ = store.create_device("phone", "nPHONE", frozenset({"review"}))
    verdict = Verdict(
        schema_version=2,
        package_id=package.package_id,
        revision=package.revision,
        action=action,  # type: ignore[arg-type]
        answers=[],
        edited_body=None,
        feedback=None,
    )
    operation, _ = store.enqueue(
        "verdict",
        device.device_id,
        f"{package.package_id}:{package.revision}",
        content_hash(canonical(verdict.model_dump(mode="json"))),
        package.package_id,
        package.revision,
        verdict.model_dump_json(),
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
    """Journal the executor phone's Action result; returns the operation ID."""
    store = MobileStore(database)
    device = next(iter(store.devices()), None)
    if device is None:
        device, _ = store.create_device(
            "phone", "nPHONE", frozenset({"action"}), executor=True
        )
    operation, _ = store.enqueue(
        "action_result",
        device.device_id,
        result.action_id,
        content_hash(canonical(result.model_dump(mode="json"))),
        result.action_id,
        None,
        result.model_dump_json(),
    )
    return operation.operation_id
