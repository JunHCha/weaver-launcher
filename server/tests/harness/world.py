"""Capture and approval go through the phone HTTP API over temporary durable stores.

Restart reopens the worker process, the scheduler and the HTTP objects over
the same directories. Only the provider sink and peer lookup are fake; no SQL
rows stand in for domain work. ``step`` is one scheduler tick and the worker
until no job is ready, so specifications use observable outcomes.
"""

import hashlib
from contextlib import contextmanager
from datetime import datetime

from fastapi.testclient import TestClient

from weaver.api.app import build_api
from weaver.config import load_config
from weaver.fabric import FabricStore, ThreadQuery
from weaver.loom.summary_state import SummaryState
from weaver.mobile.store import MobileStore
from weaver.schema import Manifest, Receipt, ReviewPackage, Verdict
from weaver.work.assemble import Plugins

from .llm import AT, TEXT, SyntheticLlm
from .loop import start

PREFIX = "/mobile/v1"
NODE = "nSYNTHETIC01"
LOGIN = "synthetic@example.invalid"


class SyntheticWhois:
    def lookup(self, host, port):
        from weaver.mobile.whois import PeerIdentity

        return PeerIdentity(NODE, LOGIN)


class World:
    def __init__(self, root, database):
        self.root = root
        self.database = database
        root.mkdir(parents=True)
        path = root / "config.toml"
        path.write_text(
            "\n".join(
                f'{key}_root = "{key}"' for key in ("archive", "vault", "state", "log")
            )
            + '\n[llm]\nbackend = "none"\n'
            + '\n[mobile]\nbind = "127.0.0.1"\n'
            + "\n[wiki]\nenabled = true\nsettle_seconds = 0\ninterval_seconds = 1\n"
        )
        self.config = load_config(path, environ={}, init_directories=True)
        self.llm = SyntheticLlm()
        self.now = datetime.fromisoformat(AT).timestamp()
        self._capture_number = 0
        self.http = None
        self.restart()
        _, token = self.mobile.create_device(
            "synthetic",
            NODE,
            frozenset({"read", "capture", "review"}),
            login_name=LOGIN,
        )
        self.headers = {"Authorization": f"Bearer {token}"}
        self.human = self.config.vault_root / "Human.md"
        self.human.write_text("합성 사람이 쓴 메모\n")

    def restart(self):
        self.close()
        self.server = start(self.config, self.database, Plugins(client=self.llm))
        self.server.now[0] = self.now
        self.archive = self.server.archive
        self.fabric = FabricStore(self.database)
        self.mobile = MobileStore(self.database)
        self.summary = SummaryState(self.database, self.config.state_root, spinner=None)
        self.http = TestClient(
            build_api(
                self.config,
                self.database,
                store=self.mobile,
                archive=self.archive,
                summary=self.summary,
            ).tailnet(SyntheticWhois()),
            base_url="https://127.0.0.1:8787",
            client=("100.108.10.0", 40000),
        )

    def close(self):
        if self.http is not None:
            self.http.close()

    def advance(self, seconds=60):
        """Move time on: job backoffs and schedules follow the database clock."""
        self.now += seconds
        self.server.now[0] = self.now
        clock = getattr(self.database.clock, "advance", None)
        if clock is not None:
            clock(seconds=seconds)

    def step(self):
        self.advance()
        self.server.tick()
        assert self.human.read_text() == "합성 사람이 쓴 메모\n"

    def run_until(self, outcome, *, passes=5):
        for _ in range(passes):
            self.step()
            if outcome():
                return
        raise AssertionError("World did not reach the requested observable outcome")

    def capture(self, text=TEXT):
        self._capture_number += 1
        cap = f"cap_{self._capture_number:026d}"
        body = text.encode()
        manifest = Manifest.model_validate(
            {
                "schema_version": 1,
                "capture_id": cap,
                "kind": "text",
                "channel": "share_text",
                "captured_at": AT,
                "occurred_at": AT,
                "payload": f"{cap}.txt",
                "sha256": hashlib.sha256(body).hexdigest(),
                "size": len(body),
                "hints": {"counterpart": None},
            }
        )
        response = self.http.put(
            f"{PREFIX}/captures/{cap}/payload",
            content=body,
            headers=self.headers | {"X-Content-SHA256": manifest.sha256},
        )
        assert response.status_code == 201, response.text
        response = self.http.put(
            f"{PREFIX}/captures/{cap}/manifest",
            content=manifest.model_dump_json(),
            headers=self.headers,
        )
        assert response.status_code == 201, response.text
        return manifest

    def receipt(self, manifest):
        cap = manifest.capture_id
        response = self.http.get(
            f"{PREFIX}/captures/{cap}/receipt", headers=self.headers
        )
        assert response.status_code == 200, response.text
        return Receipt.model_validate(response.json())

    def read_review(self):
        response = self.http.get(f"{PREFIX}/reviews", headers=self.headers)
        assert response.status_code == 200, response.text
        [entry] = response.json()["items"]
        response = self.http.get(
            f"{PREFIX}/reviews/{entry['package_id']}/revisions/{entry['revision']}",
            headers=self.headers,
        )
        assert response.status_code == 200, response.text
        return ReviewPackage.model_validate(response.json())

    def approve(self, package):
        verdict = Verdict(
            schema_version=2,
            package_id=package.package_id,
            revision=package.revision,
            action="approve",
            answers=[],
            edited_body=None,
            feedback=None,
        )
        url = f"{PREFIX}/reviews/{package.package_id}/revisions/{package.revision}"
        response = self.http.get(url, headers=self.headers)
        assert response.status_code == 200, response.text
        response = self.http.put(
            url + "/verdict",
            json=verdict.model_dump(mode="json"),
            headers=self.headers | {"If-Match": response.headers["etag"]},
        )
        assert response.status_code == 202, response.text
        return response.json()["operation_id"]

    def operation(self, operation_id):
        response = self.http.get(
            f"{PREFIX}/operations/{operation_id}", headers=self.headers
        )
        assert response.status_code == 200, response.text
        return response.json()

    def read_threads(self):
        return self.fabric.entries(ThreadQuery())

    def read_page(self, path):
        return (self.config.vault_root / "Weaver" / path).read_text()

    @contextmanager
    def llm_failure(self, task, error):
        self.llm.failures[task] = error
        try:
            yield
        finally:
            del self.llm.failures[task]
