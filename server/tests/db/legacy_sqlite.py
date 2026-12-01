"""Old per-file SQLite state, built from the live schemas in ``legacy_schemas/``.

``legacy_file`` creates one file with the committed schema (or a variant) and
the given rows. ``LegacyServer`` lays out a complete synthetic state_root and
archive_root whose values the import tests compare against by hand. No real
user data is involved.
"""

import hashlib
import json
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from weaver.config import load_config

SCHEMAS = Path(__file__).parent / "legacy_schemas"

Rows = Mapping[str, Sequence[Mapping[str, Any]]]
NO_ROWS: Rows = {}
NO_SEQUENCES: Mapping[str, int] = {}


def legacy_file(
    path: Path,
    rows: Rows = NO_ROWS,
    *,
    schema: str | None = None,
    sequences: Mapping[str, int] = NO_SEQUENCES,
    user_version: int | None = None,
    extra_schema: str = "",
    wal: bool = False,
) -> Path:
    """Create ``path`` with its live schema (``schema`` overrides) and rows.

    ``extra_schema`` adds tables old releases created on first use; ``wal``
    leaves the file in WAL mode (checkpointed on close, as a clean shutdown).
    """
    script = schema or (SCHEMAS / path.name.replace(".sqlite3", ".sql")).read_text()
    script += extra_schema
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        if wal:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(script)
        for table, items in rows.items():
            for item in items:
                columns = ", ".join(f'"{name}"' for name in item)
                marks = ", ".join("?" for _ in item)
                conn.execute(
                    f'INSERT INTO "{table}" ({columns}) VALUES ({marks})',
                    tuple(item.values()),
                )
        for name, value in sequences.items():
            conn.execute("UPDATE sqlite_sequence SET seq=? WHERE name=?", (value, name))
        if user_version is not None:
            conn.execute(f"PRAGMA user_version = {user_version}")
        conn.commit()
    finally:
        conn.close()
    return path


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_json(source_id: str, channel: str, sha: str) -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "source_id": source_id,
            "capture_id": "cap_" + source_id[4:],
            "kind": "text",
            "channel": channel,
            "captured_at": "2026-11-01T00:00:00Z",
            "occurred_at": None,
            "sha256": sha,
            "hints": {"counterpart": None},
            "payload_ref": f"payloads/{sha[:2]}/{sha}.txt",
        }
    )


WEBEX_SOURCE = "src_01JWEBEX0000000000000000AA"
SHARE_SOURCE = "src_01JSHARE0000000000000000AA"
WEBEX_SHA = "b" * 64
SHARE_SHA = "c" * 64
# A subscription CLI call recorded before records carried cli_day: its slot
# belongs to the local day of its start (the importing machine's zone).
PRE_CLI_DAY_START = "2026-11-13T03:00:00+00:00"
PRE_CLI_DAY = datetime.fromisoformat(PRE_CLI_DAY_START).astimezone().date().isoformat()
PAGE_MTIME = 1764500000.123456789
PAGE_BYTES = "# 프로젝트\r\n\n본문 줄\n".encode()
#: The Compiler tables both wiki-compiler and wiki-documents files hold.
COMPILER_ROWS: Rows = {
    "edits": [{"rev": "r1", "drafts": "[]"}],
    "edit_failures": [{"rev": "r1", "attempts": 2}],
    "edit_entries": [{"rev": "r1", "entries": "[]"}],
    "edit_proposals": [{"rev": "r1", "payload": "{}"}],
    "edit_hunks": [
        {"rev": "r1", "hunk": 0, "path": "p.md", "classification": "c", "payload": "{}"}
    ],
    "compiled_pages": [{"path": "p.md", "fingerprint": "f", "hash": "h"}],
    "generations": [{"path": "g.md", "fingerprint": "f", "result": "{}"}],
}


class LegacyServer:
    """A complete old server layout under ``root`` (state/, archive/, vault/)."""

    def __init__(self, root: Path, *, webex: bool = True, bound: bool = True) -> None:
        self.root = root
        self.state = root / "state"
        self.archive = root / "archive"
        self.vault = root / "vault"
        for directory in (
            self.state,
            self.archive,
            self.vault,
            root / "sync",
            root / "log",
        ):
            directory.mkdir(parents=True, exist_ok=True)
        self.webex = webex
        self.bound = bound

    def files(self) -> list[Path]:
        return sorted([*self.state.glob("*.sqlite3"), *self.archive.glob("*.sqlite3")])

    def config(self, database_url: str) -> Path:
        path = self.root / "config.toml"
        path.write_text(
            "\n".join(
                f'{name}_root = "{name}"'
                for name in ("sync", "archive", "vault", "state", "log")
            )
            + '\n[mobile]\nbind = "127.0.0.1"\nport = 8787\n'
            + f'[database]\nurl = "{database_url}"\n'
        )
        # An old install config: its sync_root is accepted and ignored.
        load_config(path, init_directories=True)
        return path

    def write(self, name: str, rows: Rows = NO_ROWS, **options: Any) -> Path:
        root = self.archive if name == "index.sqlite3" else self.state
        return legacy_file(root / name, rows, **options)

    def build(self) -> "LegacyServer":  # noqa: C901 - one row per old table
        """Every area with a few rows whose expected values tests spell out."""
        state = self
        state.write(
            "fabric.sqlite3",
            {
                "threads": [
                    {"seq": 1, "thread_id": "thr_a", "payload": '{"n":1}'},
                    {"seq": 2, "thread_id": "thr_b", "payload": '{"n":2}'},
                    {"seq": 3, "thread_id": "thr_c", "payload": '{"n":3}'},
                ],
                "fabric_meta": [{"key": "epoch", "value": "fab_legacy"}],
                "web_tag_corrections": [{"thread_id": "thr_b"}],
            },
            extra_schema=(
                "CREATE TABLE web_tag_corrections (thread_id TEXT PRIMARY KEY);"
            ),
        )
        state.write(
            "context.sqlite3",
            {
                "tree_nodes": [{"name": "회사", "kind": "area", "sphere": "work"}],
                "wiki": [{"name": "Router", "kind": "project", "summary": "s"}],
                "wiki_alias": [{"name": "Router", "alias": "공유기"}],
                "edited": [
                    {
                        "name": "zeta",
                        "payload": json.dumps(
                            {
                                "name": "Zeta",
                                "aliases": ["제타"],
                                "kind": "project",
                                "human_edited": True,
                                "source": "learn",
                            }
                        ),
                    }
                ],
                "project_lifecycle": [
                    {"name": "zeta", "promoted": 1, "archived": 0, "reverted": 0}
                ],
                "dismissed_tag_pairs": [{"a": "alpha", "b": "zeta"}],
                # rowid order (Zeta first) is the learned-entry fallback order.
                "learned": [
                    {"name": "Zeta", "kind": "project"},
                    {"name": "Alpha", "kind": "person"},
                ],
                "corrections": [{"observed": "알파", "name": "Alpha"}],
                "entry_origins": [
                    {
                        "name": "zeta",
                        "source_ids": json.dumps([SHARE_SOURCE]),
                        "unknown_at": None,
                        "unknown_webex": 0,
                    },
                    # An unknown write recorded before the Webex flag existed.
                    {
                        "name": "router",
                        "source_ids": "[]",
                        "unknown_at": "2026-10-01T00:00:00+00:00",
                        "unknown_webex": None,
                    },
                ],
                "origin_config": (
                    [{"key": "archive", "value": str(self.archive.resolve())}]
                    if self.bound
                    else []
                ),
            },
            extra_schema=(
                "CREATE TABLE dismissed_tag_pairs (a TEXT NOT NULL, b TEXT NOT NULL,"
                " PRIMARY KEY(a,b));"
            ),
        )
        state.write(
            "llm.sqlite3",
            {
                "llm_calls": [
                    {
                        "id": "call_z",
                        "month": "2026-10",
                        "charged_nano": 1_500_000_000,
                        "record": json.dumps(
                            {"task": "summary", "status": "ok", "cost": 0.1}
                        ),
                    },
                    {
                        "id": "call_a",
                        "month": "2026-11",
                        "charged_nano": 250_000_000,
                        "record": json.dumps({"task": "wiki", "status": "timeout"}),
                    },
                    {
                        "id": "call_b",
                        "month": "2026-11",
                        "charged_nano": 0,
                        "record": json.dumps(
                            {
                                "task": "loom.summary",
                                "backend": "codex_cli",
                                "status": "succeeded",
                                "attempts": 1,
                                "cli_day": "2026-11-30",
                                "started_at": "2026-11-30T01:00:00+00:00",
                                "elapsed_seconds": 2.5,
                                "usage": [{"input_tokens": 1200, "output_tokens": 30}],
                            }
                        ),
                    },
                    {
                        # Not refunded: the old code refunded limits only later.
                        "id": "call_c",
                        "month": "2026-11",
                        "charged_nano": 0,
                        "record": json.dumps(
                            {
                                "task": "loom.summary",
                                "backend": "claude_cli",
                                "status": "rate_limited",
                                "attempts": 1,
                                "started_at": PRE_CLI_DAY_START,
                            }
                        ),
                    },
                ],
                "cli_daily": [
                    {"day": "2026-11-30", "calls": 17},
                    {"day": PRE_CLI_DAY, "calls": 1},
                ],
                "cli_timeouts": [{"day": "2026-11-30", "calls": 2}],
                "cli_wiki_pauses": [{"day": "2026-11-29"}],
                "llm_policy_backlog": [
                    {
                        "source_id": WEBEX_SOURCE,
                        "blocked_at": "2026-11-30T01:02:03.456789+00:00",
                    }
                ],
            },
        )
        state.write(
            "alerts.sqlite3",
            {
                "alert_log": [
                    {
                        "alert_id": "alr_1",
                        "package_id": "pkg_1",
                        "thread_id": "thr_a",
                        "basis": "due",
                        "created_at": "2026-11-30T09:00:00+09:00",
                    },
                    {
                        "alert_id": "alr_2",
                        "package_id": "pkg_1",
                        "thread_id": "thr_b",
                        "basis": "due",
                        "created_at": "2026-11-30T10:00:00+09:00",
                    },
                ],
                "alert_delivery": [
                    {"alert_id": "alr_1", "body": '{"a":1}', "projected": 1},
                    {"alert_id": "alr_2", "body": None, "projected": 0},
                ],
                "alert_ack": [
                    {
                        "device_id": "dev_1",
                        "alert_id": "alr_1",
                        "received_at": "2026-11-30T00:01:00.000000+00:00",
                    }
                ],
                "wiki_alert_seen": [{"alert_id": "alr_2"}],
                "wiki_alert_events": [{"event_id": "evt_1", "alert_id": "alr_1"}],
            },
        )
        state.write(
            "mobile.sqlite3",
            {
                "meta": [
                    {"key": "server_id", "value": "srv_legacy"},
                    {"key": "feed_epoch", "value": "ep_legacy"},
                    {"key": "schema_version", "value": "1"},
                    {"key": "feed_hidden", "value": "[]"},
                ],
                "devices": [
                    {
                        "device_id": "dev_1",
                        "label": "phone",
                        "node_id": "node",
                        "login_name": None,
                        "token_hash": hashlib.sha256(b"token-1").hexdigest(),
                        "scopes": "read write",
                        "executor": 1,
                        "created_at": "2026-11-01T00:00:00.000000+00:00",
                        "revoked_at": None,
                    }
                ],
                "operations": [
                    {
                        "operation_id": "op_legacy",
                        "kind": "verdict",
                        "device_id": "dev_1",
                        "key": "pkg_1:1",
                        "content_hash": "h",
                        "status": "succeeded",
                        "error": None,
                        "target_id": "pkg_1",
                        "target_revision": 1,
                        "payload": "{}",
                        "result": None,
                        "created_at": "2026-11-30T00:00:00.000000+00:00",
                        "updated_at": "2026-11-30T00:00:01.000000+00:00",
                    }
                ],
                "feed": [
                    {
                        "seq": 3,
                        "kind": "review",
                        "resource_id": "pkg_1",
                        "revision": 1,
                        "op": "upsert",
                        "digest": "d1",
                        "body": "{}",
                    },
                    {
                        "seq": 5,
                        "kind": "alert",
                        "resource_id": "alr_1",
                        "revision": None,
                        "op": "tombstone",
                        "digest": "d2",
                        "body": None,
                    },
                ],
                "checkpoints": [
                    {
                        "device_id": "dev_1",
                        "epoch": "ep_legacy",
                        "seq": 5,
                        "updated_at": "2026-11-30T00:00:02.000000+00:00",
                    }
                ],
                "shepherds": [
                    {"instance_id": "inst_1", "device_id": "dev_1", "transport": "http"}
                ],
                "staged": [
                    {
                        "capture_id": "cap_staged",
                        "device_id": "dev_1",
                        "sha256": "d" * 64,
                        "size": 3,
                        "created_at": "2026-11-30T00:00:03.000000+00:00",
                    }
                ],
                "transports": [
                    {
                        "feature": "review",
                        "transport": "http",
                        "changed_at": "2026-11-01T00:00:00.000000+00:00",
                    }
                ],
            },
            sequences={"feed": 436},
        )
        state.write(
            "action-outbox.sqlite3",
            {
                "actions": [
                    {
                        "action_id": "act_1",
                        "idempotency_key": "idem_1",
                        "kind": "calendar.register",
                        "thread_id": "thr_c",
                        "seq": 3,
                        "source_id": SHARE_SOURCE,
                        "input_version": 1,
                        "payload": "{}",
                        "lineage": "lin",
                        "position": 0,
                        "status": "pending",
                        "attempts": 1,
                        "next_attempt_at": 1764500000.25,
                        "error": None,
                        "external_id": None,
                    }
                ],
                "meta": [
                    {"key": "cursor", "value": 3},
                    {"key": "baseline", "value": 1},
                ],
            },
        )
        state.write(
            "spinner.sqlite3",
            {
                "results": [
                    {
                        "source_id": SHARE_SOURCE,
                        "version": "v1",
                        "source": "{}",
                        "parsed": None,
                        "thread": None,
                    }
                ],
                "attempts": [
                    {
                        "id": 7,
                        "source_id": SHARE_SOURCE,
                        "version": "v1",
                        "attempt": 1,
                        "stage": "parse",
                        "status": "done",
                        "error_class": None,
                        "elapsed_seconds": 0.1,
                    }
                ],
            },
        )
        state.write(
            "webex-provenance.sqlite3",
            {
                # The unreleased first format (no format_version, message text).
                "provenance": [
                    {
                        "source_id": WEBEX_SOURCE,
                        "body": json.dumps(
                            {
                                "source_id": WEBEX_SOURCE,
                                "sha256": WEBEX_SHA,
                                "instance_id": "inst",
                                "space_id": "space_1",
                                "day": "2026-11-30",
                                "messages": [{"message_id": "m1", "text": "본문"}],
                            }
                        ),
                    }
                ]
            },
        )
        sources = [
            {
                "source_id": SHARE_SOURCE,
                "sha256": SHARE_SHA,
                "payload_ref": f"payloads/cc/{SHARE_SHA}.txt",
                "source_json": source_json(SHARE_SOURCE, "share_text", SHARE_SHA),
            }
        ]
        if self.webex:
            sources.append(
                {
                    "source_id": WEBEX_SOURCE,
                    "sha256": WEBEX_SHA,
                    "payload_ref": f"payloads/bb/{WEBEX_SHA}.txt",
                    "source_json": source_json(WEBEX_SOURCE, "webex", WEBEX_SHA),
                }
            )
        payload = self.archive / "payloads" / "cc" / f"{SHARE_SHA}.txt"
        payload.parent.mkdir(parents=True, exist_ok=True)
        payload.write_text("share")
        state.write(
            "index.sqlite3",
            {
                "sources": sources,
                "captures": [
                    {
                        "seq": 4,
                        "capture_id": "cap_" + SHARE_SOURCE[4:],
                        "source_id": SHARE_SOURCE,
                        "sha256": SHARE_SHA,
                        "manifest_json": "{}",
                        "receipt_json": '{"r":1}',
                        "capture_host": "mac",
                    }
                ],
            },
        )
        state.write(
            "runtime.sqlite3",
            {
                "sources": [
                    {
                        "source_id": "src_done",
                        "status": "done",
                        "updated_at": "2026-11-01T00:00:00+00:00",
                    },
                    {
                        "source_id": "src_failed",
                        "status": "failed",
                        "error_class": "contract",
                        "updated_at": "2026-11-01T00:00:00+00:00",
                    },
                    {
                        "source_id": "src_retry",
                        "status": "retry",
                        "updated_at": "2026-11-01T00:00:00+00:00",
                    },
                ],
                "batch_fallback": [{"source_id": "src_retry"}],
            },
        )
        state.write(
            "pipeline.sqlite3",
            {
                "items": [
                    {"source_id": SHARE_SOURCE, "payload": json.dumps({"revision": 4})}
                ],
                "revision_floors": [
                    {"source_id": SHARE_SOURCE, "revision": 2},
                    {"source_id": WEBEX_SOURCE, "revision": 7},
                ],
            },
        )
        state.write(
            "wiki.sqlite3",
            {
                "page_ids": [{"path": "pages/project.md", "id": "page_1"}],
                "pages": [
                    {
                        "path": "pages/project.md",
                        "content": PAGE_BYTES,
                        "rev": "0" * 40,
                        "readonly": 0,
                        "candidate": None,
                        "since": None,
                        "mtime": PAGE_MTIME,
                    }
                ],
                "pending": [
                    {"rev": "rev_2", "payload": "{}"},
                    {"rev": "rev_1", "payload": "{}"},
                ],
                "human_edits": [{"rev": "rev_h", "payload": "{}"}],
                "binding": [{"vault": str(self.vault.resolve()), "folder": "Weaver"}],
            },
        )
        state.write(
            "wiki-compiler.sqlite3",
            {
                "bookmark": [{"seq": 12}],
                "unclassified": [
                    {"id": "u1", "first_seen": 1764500000.5, "payload": "{}"}
                ],
                "batches": [
                    {
                        "seq": 3,
                        "fingerprint": "fp",
                        "result": "{}",
                        "bases": "{}",
                        "created_at": "2026-11-30T00:00:00.123456+00:00",
                    }
                ],
                "wiki_promotions": [{"name": "Zeta", "payload": "{}", "rejected": 1}],
                "wiki_evidence": [{"id": "e1", "counterpart": None}],
                "section_failures": [{"path": "p.md", "section": "s", "attempts": 1}],
                "batch_failures": [{"fingerprint": "fp0", "reason": "r"}],
                "wiki_project_corrections": [
                    {"thread_id": "thr_a", "name": "Zeta", "payload": "{}"}
                ],
                "wiki_project_activity": [{"name": "Zeta", "archive_seq": 4}],
                **COMPILER_ROWS,
            },
        )
        state.write(
            "wiki-documents.sqlite3",
            {
                "bookmark": [{"seq": 5}],
                "documents": [
                    {
                        "key": "k",
                        "fingerprint": "f",
                        "title": "t",
                        "bullets": "[]",
                        "cautions": "[]",
                    }
                ],
                **COMPILER_ROWS,
                "dirty": [{"key": "k"}],
                "doc_failures": [{"fingerprint": "f2", "attempts": 1}],
                "kept_old": [{"path": "old.md"}],
            },
        )
        state.write(
            "wiki-digest.sqlite3",
            {
                "bookmark": [{"id": 1, "seq": 9}],
                "pages": [{"path": "digest.md", "fingerprint": "g"}],
                "summaries": [{"path": "digest.md", "text": "요약"}],
                "generations": [
                    {"path": "digest.md", "fingerprint": "g", "result": "{}"}
                ],
                "cards": [
                    {
                        "day": "2026-11-30",
                        "key": "c",
                        "headline": "h",
                        "bullets": "[]",
                        "thread_ids": "[]",
                    }
                ],
            },
        )
        state.write(
            "wiki-feedback.sqlite3",
            {
                "feedback": [
                    {
                        "feedback_id": "fbk_1",
                        "client_key": "ck",
                        "document_id": "doc",
                        "page_key": "pk",
                        "text": "고쳐 주세요",
                        "chips": "[]",
                        "status": "done",
                        "thread_ids": "[]",
                        "created_at": "2026-11-30T00:00:00.000000+00:00",
                        "updated_at": "2026-11-30T00:00:00.000000+00:00",
                    }
                ],
                "changed": [{"page_key": "pk"}],
            },
            sequences={"feedback": 3},
        )
        state.write(
            "wiki-checkbox.sqlite3",
            {
                "rendered_done": [{"block": "b1"}],
                "discard_alerts": [{"path": "p", "digest": "d"}],
            },
        )
        state.write(
            "reference.sqlite3",
            {
                "files": [{"sphere": "work", "path": "notes/router.md", "digest": "x"}],
                "chunks": [
                    {
                        "id": 5,
                        "sphere": "work",
                        "path": "notes/router.md",
                        "heading": "Router 펌웨어",
                        "ordinal": 0,
                        "text": "라우터 펌웨어 업데이트 절차",
                        "tags_json": json.dumps(["network"]),
                        "folder": "notes",
                        "links_json": "[]",
                        "frontmatter_json": "{}",
                    }
                ],
                "vault_state": [
                    {
                        "sphere": "work",
                        "last_commit": "abc",
                        "indexed_at": "2026-11-30 01:02:03",
                    }
                ],
            },
        )
        state.write(
            "proposals.sqlite3",
            {
                "location_proposals": [
                    {
                        "fingerprint": "fp",
                        "proposal_id": "prop_1",
                        "status": "pending",
                        "updated_at": "2026-11-30T00:00:00+00:00",
                        "payload": "{}",
                    }
                ]
            },
        )
        state.write(
            "summary.sqlite3",
            {
                "packages": [
                    {"id": "pkg_2", "revision": 1, "package": "{}", "script": "{}"},
                    {"id": "pkg_1", "revision": 1, "package": "{}", "script": "{}"},
                ],
                "reviews": [
                    {
                        "id": "pkg_1",
                        "revision": 1,
                        "verdict": "{}",
                        "prepared": "{}",
                        "stage": "APPLIED",
                    }
                ],
                "source_times": [
                    {
                        "id": "pkg_1",
                        "occurred_at": "2026-11-30T09:00:00+09:00",
                        "is_fallback": 0,
                    }
                ],
                "contacts": [{"id": "pkg_1", "name": "홍길동"}],
                "superseded": [{"source_id": "src_old", "by_source_id": SHARE_SOURCE}],
                "pending_projections": [
                    {"id": "pkg_2", "revision": 1, "package": "{}"}
                ],
            },
        )
        state.write(
            "reextract.sqlite3", {"plans": [{"key": "k", "payload": "{}", "done": 1}]}
        )
        state.write("wiki-queries.sqlite3", {"bookmark": [{"id": 1, "seq": 2}]})
        return self
