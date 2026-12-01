"""One-shot text pipeline with private, durable checkpoints and atomic results.

Cache keys combine caller versions with built-in and optional adapter versions.
Results and attempts live in ``spinner_result`` and ``spinner_attempt``. Spins
run only in the one worker process (ADR-054): its Source jobs never spin the
same Source twice at once (one job per Source at a time) and its LLM calls are
serialized by the worker's LLM mutex, so no file lock is taken; offline
commands that change Spinner rows refuse to run while a worker is up. A spin
may call an LLM and so never holds a database transaction. Attempts a dead
worker left ``running`` are closed by ``recover`` when the next worker starts.
"""

import hashlib
import json
import logging
import os
import time
from collections.abc import Callable, Collection, Mapping
from functools import partial
from pathlib import Path
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from weaver.config import ServerConfig, SpinnerSettings
from weaver.db.database import Database, UnitOfWork
from weaver.db.store import Store
from weaver.llm import LlmError
from weaver.loom.call import GalaxyCallParser
from weaver.schema import Script, Source
from weaver.spinner.reviser import (
    FORMAT_VERSION,
    PROMPT_VERSION,
    ReviseHints,
    Reviser,
    parse_revision,
    revision_to_thread,
)
from weaver.spinner.text import PARSER_VERSION, SourceLocator, text_to_thread
from weaver.spinner.webex import WebexParser, WebexProvenanceStore

_LOG = logging.getLogger(__name__)

#: Columns of a ``spinner_result`` row, in the order backups record them.
RESULT_COLUMNS = ("source_id", "version", "source", "parsed", "thread")


class SpinnerResults(Store):
    """Committed Spinner checkpoints, by Source and Spinner version."""

    lock_name = "spinner"

    def recover(self) -> None:
        """Mark attempts left running by a dead owner as interrupted.

        Call only when no spin can be running: at worker start, before any
        job is claimed (one worker per database).
        """
        with self._tx() as conn:
            conn.execute(
                "UPDATE spinner_attempt SET status='interrupted' WHERE status='running'"
            )

    def start(self, source_id: str, version: str, attempt: int, stage: str) -> int:
        with self._tx() as conn:
            row = conn.execute(
                "INSERT INTO spinner_attempt (source_id, version, attempt, stage,"
                " status) VALUES (%s, %s, %s, %s, 'running') RETURNING id",
                (source_id, version, attempt, stage),
            ).fetchone()
        assert row is not None
        return int(row["id"])

    def finish(
        self,
        record: int,
        status: str,
        error_class: str | None,
        elapsed: float,
        result: tuple[str, str, Literal["parsed", "thread"], str] | None = None,
    ) -> None:
        """Close an attempt, saving its result in the same transaction."""
        with self._tx() as conn:
            if result is not None:
                _save(conn, *result)
            conn.execute(
                "UPDATE spinner_attempt SET status=%s, error_class=%s,"
                " elapsed_seconds=%s WHERE id=%s",
                (status, error_class, elapsed, record),
            )

    def save(
        self,
        source_id: str,
        version: str,
        field: Literal["parsed", "thread"],
        script: str,
    ) -> None:
        with self._tx() as conn:
            _save(conn, source_id, version, field, script)

    def checkpoint(
        self, source_id: str, version: str, source: str, *, reprocess: bool
    ) -> tuple[str, str | None, str | None] | None:
        """The stored (source, parsed, thread) before a spin, creating the row.

        ``reprocess`` discards the stored result first. Returns the row as it
        was before the spin (None when there was none or it was discarded).
        """
        with self._write() as conn:
            row = conn.execute(
                "SELECT source, parsed, thread FROM spinner_result"
                " WHERE source_id=%s AND version=%s",
                (source_id, version),
            ).fetchone()
            if row is not None and Source.model_validate_json(
                row["source"]
            ) != Source.model_validate_json(source):
                raise SpinnerError("source_identity_mismatch")
            if reprocess:
                conn.execute(
                    "DELETE FROM spinner_result WHERE source_id=%s AND version=%s",
                    (source_id, version),
                )
                row = None
            if row is not None and row["thread"] is not None:
                return row["source"], row["parsed"], row["thread"]
            conn.execute(
                "INSERT INTO spinner_result (source_id, version, source)"
                " VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                (source_id, version, source),
            )
        if row is None:
            return None
        return row["source"], row["parsed"], row["thread"]

    def revised(self, source_id: str, version: str) -> bool:
        with self._read() as conn:
            row = conn.execute(
                "SELECT 1 FROM spinner_attempt WHERE source_id=%s AND version=%s"
                " AND stage='revise' AND status='succeeded' LIMIT 1",
                (source_id, version),
            ).fetchone()
        return row is not None

    # ---- readers outside Spinner ------------------------------------------------

    def sources_for(self, source_id: str) -> list[str]:
        """Serialized Sources recorded for ``source_id``, ordered by version."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT source FROM spinner_result WHERE source_id=%s"
                ' ORDER BY version COLLATE "C"',
                (source_id,),
            ).fetchall()
        return [str(row["source"]) for row in rows]

    def rows(self, source_ids: Collection[str]) -> list[dict[str, Any]]:
        """Whole result rows for ``source_ids`` (backups)."""
        with self._read() as conn:
            rows = conn.execute(
                f"SELECT {', '.join(RESULT_COLUMNS)} FROM spinner_result"
                ' WHERE source_id = ANY(%s) ORDER BY version COLLATE "C"',
                (list(source_ids),),
            ).fetchall()
        return [dict(row) for row in rows]

    def discard(self, source_ids: Collection[str]) -> int:
        """Delete every version's result for ``source_ids``; attempts stay."""
        with self._write() as conn:
            return conn.execute(
                "DELETE FROM spinner_result WHERE source_id = ANY(%s)",
                (sorted(source_ids),),
            ).rowcount

    def fingerprint_rows(self) -> list[tuple[object, ...]]:
        """Every result and attempt at one point in time."""
        with self._snapshot() as conn:
            results = conn.execute(
                f"SELECT {', '.join(RESULT_COLUMNS)} FROM spinner_result"
                ' ORDER BY source_id COLLATE "C", version COLLATE "C"'
            ).fetchall()
            attempts = conn.execute(
                "SELECT id, source_id, version, attempt, stage, status, error_class,"
                " elapsed_seconds FROM spinner_attempt ORDER BY id"
            ).fetchall()
        return [tuple(row.values()) for row in results] + [
            tuple(row.values()) for row in attempts
        ]


def _save(
    conn: Any,
    source_id: str,
    version: str,
    field: Literal["parsed", "thread"],
    script: str,
) -> None:
    conn.execute(
        f"UPDATE spinner_result SET {field}=%s WHERE source_id=%s AND version=%s",
        (script, source_id, version),
    )


class SpinnerError(ValueError):
    """Permanent unsupported input or adapter-contract error."""


class SpinnerTransientError(Exception):
    """Only this explicit adapter signal requests Spinner-level retries."""


class TextParser(Protocol):
    """Galaxy call-script (#56) and replaceable channel parser boundary."""

    # Optional at runtime; unversioned adapters rely on the caller version.
    @property
    def version(self) -> str | None:
        return None

    def parse(self, source: Source, text: str) -> Script: ...


class Spinner:
    def __init__(
        self,
        store: SourceLocator,
        state_root: Path,
        *,
        database: Database | UnitOfWork,
        configuration_version: str,
        timezone: ZoneInfo | None = None,
        parsers: Mapping[str, TextParser] | None = None,
        reviser: Reviser | None = None,
        revision_threshold: int = 0,
        settings: SpinnerSettings | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not configuration_version.strip():
            raise ValueError("configuration_version must be nonempty")
        if revision_threshold < 0:
            raise ValueError("revision_threshold must not be negative")
        state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.results = SpinnerResults(database)
        self._store = store
        self._timezone = timezone or ZoneInfo("Asia/Seoul")
        self._parsers: dict[str, TextParser] = {
            "call": GalaxyCallParser(),
            "webex": WebexParser(WebexProvenanceStore(database)),
        }
        self._parsers.update(parsers or {})
        self._reviser = reviser
        # Calls at most this long skip revision here: Loom corrects them while
        # summarizing, in the same LLM call.
        self._threshold = revision_threshold
        fingerprint = json.dumps(
            [
                configuration_version,
                self._timezone.key,
                PARSER_VERSION,
                PROMPT_VERSION,
                FORMAT_VERSION,
                sorted(
                    (channel, getattr(parser, "version", None))
                    for channel, parser in self._parsers.items()
                ),
                getattr(reviser, "version", None),
                revision_threshold,
            ],
            ensure_ascii=True,
            separators=(",", ":"),
        )
        self._version = f"{configuration_version}:{hashlib.sha256(fingerprint.encode()).hexdigest()}"
        self._settings = settings or SpinnerSettings()
        self._clock = clock
        self._sleep = sleep

    @classmethod
    def from_config(
        cls,
        store: SourceLocator,
        config: ServerConfig,
        *,
        database: Database | UnitOfWork,
        configuration_version: str,
        parsers: Mapping[str, TextParser] | None = None,
        reviser: Reviser | None = None,
        revision_threshold: int = 0,
    ) -> "Spinner":
        return cls(
            store,
            config.state_root,
            database=database,
            configuration_version=configuration_version,
            timezone=config.time.zone,
            settings=config.spinner.retry,
            parsers=parsers,
            reviser=reviser,
            revision_threshold=revision_threshold,
        )

    @property
    def version(self) -> str:
        """The cache key under which this configuration stores its results."""
        return self._version

    def _start(self, source: Source, attempt: int, stage: str) -> int:
        _LOG.info(
            "spinner source_id=%s version=%s attempt=%d stage=%s",
            source.source_id,
            self._version,
            attempt,
            stage,
        )
        return self.results.start(source.source_id, self._version, attempt, stage)

    def _finish(
        self,
        record: int,
        started: float,
        error: BaseException | None,
        *,
        source: Source | None = None,
        result: Script | None = None,
        field: Literal["parsed", "thread"] | None = None,
    ) -> None:
        elapsed = max(0.0, self._clock() - started)
        # Never store exception messages: injected adapters may include content.
        category = (
            "interrupted"
            if error is not None and not isinstance(error, Exception)
            else "llm"
            if isinstance(error, LlmError)
            else "transient"
            if isinstance(error, SpinnerTransientError)
            else "permanent"
            if error is not None
            else None
        )
        status = (
            "interrupted"
            if category == "interrupted"
            else "failed"
            if error
            else "succeeded"
        )
        saved = (
            (source.source_id, self._version, field, result.model_dump_json())
            if source is not None and result is not None and field is not None
            else None
        )
        self.results.finish(record, status, category, elapsed, saved)
        _LOG.info(
            "spinner record=%d status=%s elapsed_seconds=%f",
            record,
            category or "succeeded",
            elapsed,
        )

    def _run(
        self,
        source: Source,
        attempt: int,
        stage: str,
        operation: Callable[[], Script],
        *,
        field: Literal["parsed", "thread"] | None = None,
    ) -> Script:
        record = self._start(source, attempt, stage)
        started = self._clock()
        try:
            try:
                result = operation()
                # Revalidate injected adapters, including unchecked model_copy output.
                result = Script.model_validate(result.model_dump())
            except ValidationError:
                raise SpinnerError("invalid_adapter_thread") from None
            if (result.source_id, result.channel, result.occurred_at) != (
                source.source_id,
                source.channel,
                source.occurred_at,
            ):
                raise SpinnerError("thread_provenance_mismatch")
        except BaseException as error:
            self._finish(record, started, error)
            raise
        self._finish(record, started, None, source=source, result=result, field=field)
        return result

    def _parse(self, source: Source) -> Script:
        if source.kind != "text":
            raise SpinnerError("unsupported_kind: audio capture is not supported")
        if source.channel not in {"kakao", "share_text", "call", "webex"}:
            raise SpinnerError("unsupported_text_channel")
        if source.channel == "call" and source.channel not in self._parsers:
            raise SpinnerError("call_parser_not_configured")
        archived = self._store.locate(source.source_id)
        if archived.source != source:
            raise SpinnerError("archive_source_mismatch")
        fd = os.open(
            archived.payload_path,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        )
        with os.fdopen(fd, "rb") as stream:
            payload = stream.read()
        if hashlib.sha256(payload).hexdigest() != source.sha256:
            raise SpinnerError("payload_mismatch")
        try:
            text = payload.decode("utf-8")
        except UnicodeError:
            raise SpinnerError("unsupported_encoding") from None
        if "\x00" in text:
            raise SpinnerError("unsupported_encoding")
        parser = self._parsers.get(source.channel)
        if parser is not None:
            return parser.parse(source, text)
        return text_to_thread(source, text, timezone=self._timezone)

    def _revise(self, source: Source, parsed: Script) -> Script:
        if self._reviser is None:
            raise SpinnerError("call_reviser_not_configured")
        serialized = self._reviser.revise(
            parsed, ReviseHints(counterpart=source.hints.counterpart)
        )
        return revision_to_thread(parse_revision(serialized), parsed)

    def was_revised(self, source: Source) -> bool:
        """Whether this version's revision step committed for the source."""
        return self.results.revised(source.source_id, self._version)

    def save_revised(
        self, source: Source, script: Script, *, results: SpinnerResults | None = None
    ) -> None:
        """Replace the stored result with a Script corrected elsewhere (by Loom).

        ``results`` bound to a Unit of Work stores it in that unit.
        """
        script = Script.model_validate(script.model_dump())
        if (script.source_id, script.channel, script.occurred_at) != (
            source.source_id,
            source.channel,
            source.occurred_at,
        ):
            raise SpinnerError("thread_provenance_mismatch")
        (results or self.results).save(
            source.source_id, self._version, "thread", script.model_dump_json()
        )

    def spin(self, source: Source, *, reprocess: bool = False) -> Script:
        """Return only a committed complete Script, preserving failed checkpoints."""
        return self._run(source, 0, "spin", partial(self._spin, source, reprocess))

    def parse_for_batch(self, source: Source) -> Script:
        """Read and parse locally without invoking a long-call reviser."""
        return self._parse(source)

    def _spin(self, source: Source, reprocess: bool) -> Script:
        if source.channel == "call":
            if "call" not in self._parsers:
                raise SpinnerError("call_parser_not_configured")
            if self._reviser is None and self._threshold == 0:
                raise SpinnerError("call_reviser_not_configured")
        row = self.results.checkpoint(
            source.source_id,
            self._version,
            source.model_dump_json(),
            reprocess=reprocess,
        )
        if row is not None and row[2] is not None:
            return Script.model_validate_json(row[2])
        parsed = Script.model_validate_json(row[1]) if row and row[1] else None
        delay = self._settings.backoff_seconds
        for attempt in range(1, self._settings.max_attempts + 1):
            total = self._start(source, attempt, "total")
            started = self._clock()
            try:
                if parsed is None:
                    parsed = self._run(
                        source,
                        attempt,
                        "parse",
                        lambda: self._parse(source),
                        field="parsed",
                    )
                result = parsed
                if source.channel == "call" and len(parsed.text) > self._threshold:
                    result = self._run(
                        source,
                        attempt,
                        "revise",
                        partial(self._revise, source, parsed),
                        field="thread",
                    )
                else:
                    self.results.save(
                        source.source_id,
                        self._version,
                        "thread",
                        result.model_dump_json(),
                    )
            except BaseException as error:
                self._finish(total, started, error)
                if (
                    isinstance(error, LlmError)
                    or not isinstance(error, SpinnerTransientError)
                    or attempt == self._settings.max_attempts
                ):
                    raise
                self._sleep(delay)
                delay = min(delay * 2, self._settings.max_backoff_seconds)
            else:
                self._finish(total, started, None)
                return result
        raise AssertionError("unreachable")
