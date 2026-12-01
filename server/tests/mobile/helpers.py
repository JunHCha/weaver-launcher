"""Synthetic harness for the phone API: fake whois, private stores, no network.

Nothing here touches a real LLM, a vault, ~/Weaver-device-test or a tailnet.
"""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from weaver.action import ActionDispatch, ActionOutbox
from weaver.alert.delivery import AlertDelivery
from weaver.api.app import build_api
from weaver.archive import ArchiveStore
from weaver.config import ReviewRetrySettings, ServerConfig, load_config
from weaver.context import ContextDictionary
from weaver.fabric import FabricStore
from weaver.jobs.worker import Worker
from weaver.loom.summary_review import SummaryReview
from weaver.loom.summary_state import SummaryState
from weaver.mobile.reviews import ReviewService
from weaver.mobile.store import MobileStore
from weaver.mobile.whois import PeerIdentity, WhoisUnavailable
from weaver.schema import Manifest, ReviewPackage, ThreadDraft
from weaver.work.gate import GatedLlm
from weaver.work.reviews import APPLY, ReviewWork

ROOT = Path(__file__).resolve().parents[3]
SID = "src_01ARZ3NDEKTSV4RRFFQ69G5FAV"
CAP = "cap_01ARZ3NDEKTSV4RRFFQ69G5FA0"
CAP2 = "cap_01ARZ3NDEKTSV4RRFFQ69G5FA1"
BODY = "합성 공유 텍스트: 내일 점검 회의".encode()
NOW = datetime(2026, 11, 7, 6, 0, tzinfo=UTC)
NODE = "nPHONE0001"
LOGIN = "owner@example.com"


class FakeWhois:
    """Names the peer as one fixed node, or nobody (``identity = None``)."""

    def __init__(self) -> None:
        self.identity: PeerIdentity | None = PeerIdentity(NODE, LOGIN)
        self.unavailable = False  # tailscaled could not answer
        self.calls: list[tuple[str, int]] = []

    def lookup(self, host: str, port: int) -> PeerIdentity | None:
        self.calls.append((host, port))
        if self.unavailable:
            raise WhoisUnavailable
        return self.identity


class ApprovalLlm:
    """The approval model at the provider boundary: a summary body and no
    Thread, or ``fail`` raised (counted in ``calls``)."""

    def __init__(self) -> None:
        self.fail: Exception | None = None
        self.calls = 0

    def generate_json(self, task: str, system: str, user: str, schema: Any) -> Any:
        self.calls += 1
        if self.fail is not None:
            raise self.fail
        return schema.model_validate(
            {"body": "합성 승인 요약", "corrections": [], "threads": []}
        )

    def generate_text(self, task: str, system: str, user: str) -> str:
        raise AssertionError("unexpected text call")


def record_review(
    database: Any, package_id: str, revision: int, verdict: Any, stage="APPLIED"
) -> None:
    """A decision as the review journal records it (whatever delivered it)."""
    raw = verdict if isinstance(verdict, str) else verdict.model_dump_json()
    with database.connection() as conn:
        conn.execute(
            "INSERT INTO summary_review (id, revision, verdict, prepared, stage)"
            " VALUES (%s, %s, %s, '{}', %s) ON CONFLICT (id, revision)"
            " DO UPDATE SET verdict=excluded.verdict, stage=excluded.stage",
            (package_id, revision, raw, stage),
        )


def write_config(root: Path, mobile: str = "") -> ServerConfig:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "config.toml"
    path.write_text(
        "\n".join(
            f'{name}_root = "{name}"' for name in ("archive", "vault", "state", "log")
        )
        + '\n[mobile]\nbind = "127.0.0.1"\nport = 8787\n'
        + mobile
    )
    return load_config(path, init_directories=True)


class Harness:
    """One phone API server; ``databases(tmp_path)`` gives its PostgreSQL state."""

    def __init__(
        self,
        databases: Any,
        tmp_path: Path,
        mobile: str = "",
        clock: Any = None,
        phone_streams: Any = None,
    ) -> None:
        self.config = write_config(tmp_path, mobile)
        self.database = databases(tmp_path)
        self.whois = FakeWhois()
        self.store = MobileStore(self.database)
        self.archive = ArchiveStore.from_config(self.database, self.config)
        self.summary = SummaryState(self.database, self.config.state_root, spinner=None)
        self.fabric = FabricStore(self.database)
        self.outbox = ActionOutbox(self.database)
        self.actions = ActionDispatch(self.outbox, self.fabric)
        self.reviews = ReviewService(
            self.summary, self.store, database=self.database, failure_limit=3
        )
        self.alerts = AlertDelivery(self.database)
        # The worker's review.apply over the real stores; only the model is fake.
        self.llm = ApprovalLlm()
        self.worker = Worker(self.database, worker_id="harness")
        work = ReviewWork(
            database=self.database,
            review=SummaryReview(
                GatedLlm(self.llm, self.database, backend="anthropic"),
                ContextDictionary(self.database, archive=None),
                self.fabric,
                self.config.archive_root / "summaries",
                database=self.database,
            ),
            lookup=None,
            backend="anthropic",
            retry=ReviewRetrySettings(
                max_attempts=3, backoff_seconds=1, max_backoff_seconds=4
            ),
            failure_limit=3,
        )
        self.worker.register(APPLY, work.apply, on_exhausted=work.on_exhausted)
        self.api = build_api(
            self.config,
            self.database,
            store=self.store,
            archive=self.archive,
            summary=self.summary,
            clock=clock,
            phone_streams=phone_streams,
        )
        self.app = self.api.tailnet(self.whois)
        self.client = TestClient(
            self.app, base_url="https://127.0.0.1:8787", client=("100.108.10.0", 40000)
        )

    def pair(
        self,
        *scopes: str,
        node: str = NODE,
        executor: bool = False,
        label: str = "fold",
    ) -> dict[str, str]:
        device, token = self.store.create_device(
            label,
            node,
            frozenset(scopes or ("read", "capture", "review", "edit")),
            login_name=LOGIN,
            executor=executor,
        )
        self.device = device
        return {"Authorization": f"Bearer {token}"}

    def add_package(
        self, package_id: str = "pkg_a", revision: int = 1
    ) -> ReviewPackage:
        package = ReviewPackage.model_validate(
            {
                "schema_version": 2,
                "package_id": package_id,
                "source_id": SID,
                "revision": revision,
                "title": "합성 검토",
                "source_text": "합성 본문",
                "source_type": "share_text",
                "draft_body": "초안",
                "questions": [],
                "stage": "검토",
                "stage_times": {"검토": NOW.isoformat()},
            }
        )
        self.summary.save_package(package, "script")
        return package

    def tick(self, seconds: float = 0) -> None:
        """Move the database clock, then run ``review.apply`` until idle."""
        if seconds:
            self.database.clock.advance(seconds=seconds)
        while self.worker.run_once() is not None:
            pass


def verdict(
    package_id: str = "pkg_a", revision: int = 1, **changes: Any
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema_version": 2,
        "package_id": package_id,
        "revision": revision,
        "action": "approve",
        "answers": [],
        "edited_body": None,
        "feedback": None,
    }
    data.update(changes)
    return data


def manifest(capture_id: str = CAP, body: bytes = BODY, **changes: Any) -> Manifest:
    raw = json.loads((ROOT / "schema" / "examples" / "Manifest.json").read_text())
    raw |= {
        "capture_id": capture_id,
        "payload": f"{capture_id}.txt",
        "sha256": hashlib.sha256(body).hexdigest(),
        "size": len(body),
    }
    raw.update(changes)
    return Manifest.model_validate(raw)


def thread(key: str, **changes: Any) -> ThreadDraft:
    data: dict[str, Any] = dict(
        thread_id=key,
        kind="기록",
        content=key,
        occurred_at=NOW,
        recorded_at=NOW,
        tags=[],
        field=None,
        value=None,
        source_id=SID,
        actor="human",
        direction=None,
        resolves=None,
        retracts=None,
        correction=None,
    )
    data.update(changes)
    return ThreadDraft.model_validate(data)


def upload(
    h: Harness, headers: dict[str, str], capture_id: str = CAP, body: bytes = BODY
) -> Any:
    return h.client.put(
        f"/mobile/v1/captures/{capture_id}/payload",
        content=body,
        headers={
            **headers,
            "X-Content-SHA256": hashlib.sha256(body).hexdigest(),
            "Content-Type": "application/octet-stream",
        },
    )


def put_manifest(h: Harness, headers: dict[str, str], m: Manifest | None = None) -> Any:
    m = m or manifest()
    return h.client.put(
        f"/mobile/v1/captures/{m.capture_id}/manifest",
        content=m.model_dump_json(),
        headers=headers,
    )


def schedule(
    key: str, *, tags: tuple[str, ...] = ("홍길동",), **changes: Any
) -> ThreadDraft:
    data: dict[str, Any] = dict(
        kind="일정",
        content="주간 회의",
        tags=list(tags),
        field="schedule",
        value={
            "start": "2026-12-01T10:00:00+09:00",
            "end": None,
            "timezone": "Asia/Seoul",
        },
        actor="ai_approved",
    )
    data.update(changes)
    return thread(key, **data)


def result(
    action_id: str, outcome: str = "completed", **changes: Any
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema_version": 2,
        "action_id": action_id,
        "outcome": outcome,
        "external_id": "content://calendar/events/7"
        if outcome == "completed"
        else None,
        "attempts": 1,
        "finished_at": "2026-11-07T15:45:00+09:00",
        "error": None if outcome == "completed" else "provider_error",
    }
    data.update(changes)
    return data


def receive_pipeline(
    h: Harness, source_id: str = SID, capture_id: str = CAP, *, at: datetime = NOW
) -> Any:
    """One synthetic pipeline observation in the harness's progress journal."""
    from weaver.runtime.progress import PipelineJournal
    from weaver.schema import Source

    journal = PipelineJournal(h.database)
    source = Source.model_validate(
        {
            "schema_version": 1,
            "source_id": source_id,
            "capture_id": capture_id,
            "kind": "text",
            "channel": "share_text",
            "captured_at": "2026-11-07T00:00:00Z",
            "occurred_at": None,
            "sha256": "a" * 64,
            "hints": {"counterpart": None},
            "payload_ref": "payloads/example.txt",
        }
    )
    journal.receive(source, at)
    return journal
