"""Durable bounded per-page generation cache, private to each consumer's state."""

import hashlib
import json
from collections.abc import Callable

from weaver.db.database import Database, UnitOfWork
from weaver.db.store import Store, storable

SCOPES = ("wiki-compiler", "wiki-documents", "wiki-digest")


def fingerprint(value: object) -> str:
    """Hash all inputs that determine a generated result."""
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


class GenerationCache(Store):
    """Keep the latest validated result until its page write succeeds.

    ``scope`` is the consumer's former SQLite file and store lock.
    """

    def __init__(self, source: Database | UnitOfWork, scope: str) -> None:
        super().__init__(source)
        if scope not in SCOPES:
            raise ValueError(f"unknown generation scope: {scope}")
        self.scope = scope
        self.lock_name = scope

    def get(self, path: str, inputs: object, generate: Callable[[], str]) -> str:
        key = fingerprint(inputs)
        with self._read() as conn:
            row = conn.execute(
                "SELECT result FROM wiki_generation"
                " WHERE scope=%s AND path=%s AND fingerprint=%s",
                (self.scope, path, key),
            ).fetchone()
        if row is not None:
            return str(row["result"])
        # Model output may hold NUL, which text rejects: cache and return the
        # same storable text so a replay writes identical bytes.
        result = str(storable(generate()))
        with self._write() as conn:
            conn.execute(
                "INSERT INTO wiki_generation (scope, path, fingerprint, result)"
                " VALUES (%s, %s, %s, %s) ON CONFLICT (scope, path) DO UPDATE"
                " SET fingerprint=excluded.fingerprint, result=excluded.result",
                (self.scope, path, key, result),
            )
        return result

    def discard(self, path: str) -> None:
        """Remove a result only after its write has completed."""
        with self._write() as conn:
            conn.execute(
                "DELETE FROM wiki_generation WHERE scope=%s AND path=%s",
                (self.scope, path),
            )
