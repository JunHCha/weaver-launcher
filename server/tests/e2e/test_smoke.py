"""HTTP capture smoke through the same assembly used by ``weaver run``.

Only the LlmClient and the Tailscale peer lookup are replaced. Captures arrive
through the phone API; all stores, parsers, drafting and review journals are
real. A capture becomes exactly one review however often it is retried, and an
incomplete or invalid upload leaves no Source behind. ADR-028 defers audio:
Galaxy call scripts are text.
"""

import hashlib
import json
import threading
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker

from weaver.config import load_config
from weaver.mobile.api import create_app
from weaver.mobile.store import MobileStore
from weaver.mobile.whois import PeerIdentity
from weaver.runtime.assemble import Plugins, build_runtime
from weaver.schema import Manifest, Receipt, ReviewPackage

ROOT = Path(__file__).resolve().parents[3]
AT = "2026-11-07T15:32:00+09:00"
EXCERPT = "내일 점검 회의를 요청합니다."
TEXT = f"김민수: {EXCERPT}"
CALL = f"AI로 생성된 콘텐츠입니다\n\n점검 통화\n\n나  (00:01)\n{TEXT}\n\n김민수  (00:03)\n금요일까지 자료를 보내 주세요.\n"
PREFIX = "/mobile/v1"
NODE = "nSYNTHETIC01"
LOGIN = "synthetic@example.invalid"


def example(name):
    return json.loads((ROOT / "schema" / "examples" / f"{name}.json").read_text())


def read_wire(data, model):
    schema = json.loads((ROOT / "schema" / f"{model.__name__}.schema.json").read_text())
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(data)
    return model.model_validate(data)


class SyntheticWhois:
    def lookup(self, host, port):
        return PeerIdentity(NODE, LOGIN)


class DeterministicLlm:
    """Valid structured replies with real extraction/linking validation afterward."""

    def __init__(self):
        self.calls = []
        self.low_confidence = False
        self.fail_extract = False
        self.names = ("김민수", "점검")

    def generate_json(self, task, system, user, schema):
        payload = json.loads(user)
        self.calls.append((task, payload))
        if task == "spinner.revise":
            return schema.model_validate(
                {
                    "segments": [
                        {"segment_id": s["segment_id"], "text": s["text"]}
                        for s in payload["segments"]
                    ]
                }
            )
        if task == "loom.summary":
            return schema.model_validate(
                {"script": payload["script"], "body": "요약", "questions": []}
            )
        raise AssertionError(task)

    def generate_text(self, *args, **kwargs):
        pytest.fail("pipeline must use structured LLM calls")


class World:
    def __init__(self, config, database):
        self.config = config
        self.database = database
        self.client = DeterministicLlm()
        self.now = datetime.fromisoformat(AT).timestamp()
        self.bodies = {}
        self.http = None
        self.restart()
        _, token = MobileStore(database).create_device(
            "synthetic",
            NODE,
            frozenset({"read", "capture", "review"}),
            login_name=LOGIN,
        )
        self.headers = {"Authorization": f"Bearer {token}"}
        self.human = config.vault_root / "Human.md"
        self.human.write_text("사람이 쓴 합성 메모\n")
        self.initial_vault = self.vault()

    def restart(self):
        if self.http is not None:
            self.http.close()
        self.runtime = build_runtime(
            self.config,
            database=self.database,
            plugins=Plugins(client=self.client),
            environ={},
        )
        self.runtime.clock = lambda: self.now
        # One complete run-loop pass, then a completion condition instead of sleep.
        self.runtime._wait = lambda delay: True
        self.http = TestClient(
            create_app(
                self.config,
                SyntheticWhois(),
                database=self.database,
                archive=self.runtime.feed,
            ),
            base_url="https://127.0.0.1:8787",
            client=("100.108.10.0", 40000),
        )

    def tick(self):
        self.runtime.run(threading.Event())
        assert self.runtime.consecutive_failures == 0
        assert self.human.read_text() == "사람이 쓴 합성 메모\n"

    def manifest(self, n=1, *, text=TEXT, channel="share_text", kind="text"):
        cap = f"cap_{n:026d}"
        body = text.encode()
        extension = "m4a" if kind == "fleece" else "txt"
        data = example("Manifest") | {
            "capture_id": cap,
            "kind": kind,
            "channel": channel,
            "captured_at": AT,
            "occurred_at": AT,
            "payload": f"{cap}.{extension}",
            "sha256": hashlib.sha256(body).hexdigest(),
            "size": len(body),
        }
        Manifest.model_validate(data)
        self.bodies[cap] = body
        return data

    def upload(self, manifest):
        cap = manifest["capture_id"]
        return self.http.put(
            f"{PREFIX}/captures/{cap}/payload",
            content=self.bodies[cap],
            headers=self.headers | {"X-Content-SHA256": manifest["sha256"]},
        )

    def send_manifest(self, manifest):
        return self.http.put(
            f"{PREFIX}/captures/{manifest['capture_id']}/manifest",
            content=json.dumps(manifest, ensure_ascii=False),
            headers=self.headers,
        )

    def capture(self, n=1, **kwargs):
        manifest = self.manifest(n, **kwargs)
        assert self.upload(manifest).status_code == 201
        response = self.send_manifest(manifest)
        assert response.status_code == 201, response.text
        return manifest

    def receipt(self, manifest):
        response = self.http.get(
            f"{PREFIX}/captures/{manifest['capture_id']}/receipt", headers=self.headers
        )
        assert response.status_code == 200, response.text
        result = read_wire(response.json(), Receipt)
        assert result.schema_version == 1
        assert result.capture_id == manifest["capture_id"]
        assert result.sha256 == manifest["sha256"]
        assert result.received_at.utcoffset() is not None
        source = self.runtime.feed.get(result.source_id)
        archived = self.runtime.feed.locate(result.source_id).payload_path
        assert not archived.is_relative_to(self.config.vault_root)
        assert archived.read_bytes() == self.bodies[manifest["capture_id"]]
        assert source.sha256 == result.sha256
        return result

    def proposals(self):
        listed = self.http.get(f"{PREFIX}/reviews", headers=self.headers)
        assert listed.status_code == 200, listed.text
        packages = []
        for entry in listed.json()["items"]:
            response = self.http.get(
                f"{PREFIX}/reviews/{entry['package_id']}/revisions/{entry['revision']}",
                headers=self.headers,
            )
            packages.append(ReviewPackage.model_validate(response.json()))
        return packages

    def vault(self):
        return {
            p.relative_to(self.config.vault_root): p.read_bytes()
            for p in self.config.vault_root.rglob("*")
            if p.is_file()
        }

    def untouched(self):
        assert self.vault() == self.initial_vault


@pytest.fixture
def world(tmp_path, monkeypatch, database):
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        "\n".join(
            f'{key}_root = "{key}"' for key in ("archive", "vault", "state", "log")
        )
        + '\n[llm]\nbackend = "none"\n'
        + '\n[mobile]\nbind = "127.0.0.1"\n'
    )
    world = World(load_config(config_file, environ={}, init_directories=True), database)
    yield world
    world.http.close()


def test_fleece_is_archived_but_permanently_unsupported(world):
    manifest = world.capture(
        kind="fleece", channel="call", text="synthetic audio bytes"
    )
    receipt = world.receipt(manifest)
    world.tick()
    assert world.runtime.ledger.failures() == [
        {"source_id": receipt.source_id, "error_class": "SpinnerError"}
    ]
    world.restart()
    world.tick()
    assert world.runtime.ledger.counts() == {"failed": 1}
    world.untouched()


@pytest.mark.parametrize("invalid", ["missing_manifest", "hash", "version"])
def test_incomplete_or_invalid_capture_normalizes_once(world, invalid):
    manifest = world.manifest()
    assert world.upload(manifest).status_code == 201
    if invalid != "missing_manifest":
        broken = manifest | (
            {"sha256": "0" * 64} if invalid == "hash" else {"schema_version": 99}
        )
        assert world.send_manifest(broken).status_code in (409, 422)
    world.tick()
    assert not world.proposals() and not world.client.calls
    assert not world.runtime.feed.sources()
    missing = world.http.get(
        f"{PREFIX}/captures/{manifest['capture_id']}/receipt", headers=world.headers
    )
    assert missing.status_code == 404
    assert world.send_manifest(manifest).status_code == 201
    world.receipt(manifest)
    world.tick()
    first = world.proposals()
    assert len(first) == 1
    assert world.send_manifest(manifest).status_code == 200  # a lost response, resent
    world.tick()
    assert world.proposals() == first
    assert len(world.runtime.feed.sources()) == len(world.client.calls) == 1
    world.untouched()
