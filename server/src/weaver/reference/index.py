"""Index of reference vault chunks, searched like the SQLite FTS5 trigram index.

A query keeps its words of three or more characters. A chunk matches when one
of them occurs case-insensitively inside its heading, text, tags or folder (a
substring match, as FTS5's trigram tokenizer gave). Matches rank by FTS5's
bm25 formula over the same trigram document lengths, then by path and ordinal.
PostgreSQL's pg_trgm index only speeds up the substring test.
"""

import hashlib
import json
import os
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from psycopg.types.json import Jsonb
from pydantic import JsonValue

from weaver.db.conn import Conn
from weaver.db.database import Database, UnitOfWork
from weaver.db.store import Store, storable
from weaver.llm.policy import mask_secrets
from weaver.reference.chunks import EXCLUDED_DIRS, Document, indexable, parse
from weaver.wiki.store import normalize_path

MAX_LIMIT = 20
# Query bounds. Callers pass a document title (at most 40 characters) or a
# person's search words, far below both; a longer query keeps its first words
# in order and each word its first characters (a prefix still matches every
# chunk the whole word matched).
MAX_QUERY_WORDS = 16
MAX_WORD_CHARS = 64
_TOKEN = re.compile(r"\w+")
# FTS5 bm25 parameters (fts5_aux.c).
_K1 = 1.2
_B = 0.75

Mapper = Callable[[Sequence[str], str], tuple[str, ...]]


@dataclass(frozen=True)
class RefChunk:
    sphere: str
    path: str
    heading: str
    ordinal: int
    text: str
    tags: tuple[str, ...]
    folder: str
    links: tuple[str, ...]
    commit: str | None
    score: float
    match: Literal["tag", "fts"]


@dataclass(frozen=True)
class SyncReport:
    sphere: str
    commit: str | None
    full: bool
    indexed: int
    removed: int
    skipped: int


def walk(root: Path, wiki_folder: str | None, include: Sequence[str] = ()) -> list[str]:
    """Indexable Markdown paths under ``root`` (relative, symlinks not followed)."""
    prefixes = [normalize_path(p).strip("/") for p in include]
    found: list[str] = []
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in EXCLUDED_DIRS]
        base = Path(current).relative_to(root)
        for name in files:
            rel = (base / name).as_posix()
            key = normalize_path(rel)
            if not indexable(PurePosixPath(key), wiki_folder=wiki_folder):
                continue
            if prefixes and not any(
                key == p or key.startswith(p + "/") for p in prefixes
            ):
                continue
            found.append(rel)
    return sorted(found)


_WIKI_LINK = re.compile(r"\[\[([^\]\n]*)\]\]")


def _mask_links(text: str) -> str:
    """mask_secrets leaves ``[[...]]`` alone, but a link target can hold a secret."""
    return _WIKI_LINK.sub(lambda m: f"[[{mask_secrets(m.group(1))}]]", text)


def _mask_json(value: JsonValue) -> JsonValue:
    if isinstance(value, str):
        return mask_secrets(value)
    if isinstance(value, list):
        return [_mask_json(v) for v in value]
    if isinstance(value, dict):
        return {k: _mask_json(v) for k, v in value.items()}
    return value


def _fold(text: str) -> str:
    """Case-fold one character at a time, keeping the length (FTS5 trigram)."""
    return "".join(lower if len(lower := char.lower()) == 1 else char for char in text)


def _trigrams(text: str) -> int:
    return max(0, len(text) - 2)


def _search_columns(heading: str, text: str, tags: str, folder: str) -> tuple[str, int]:
    """The folded searchable text and its trigram count (bm25 document length).

    Columns are joined by a newline: a search word (``\\w+``) never spans one.
    """
    columns = [_fold(value) for value in (heading, text, tags, folder)]
    return "\n".join(columns), sum(_trigrams(value) for value in columns)


def _match_tokens(query: str) -> list[str]:
    """Search words of three or more characters, folded, in query order.

    At most ``MAX_QUERY_WORDS`` words, each cut to ``MAX_WORD_CHARS``.
    """
    words = [
        _fold(t)
        for t in _TOKEN.findall(unicodedata.normalize("NFC", query))
        if len(t) >= 3
    ]
    return [word[:MAX_WORD_CHARS] for word in words[:MAX_QUERY_WORDS]]


def _self_overlaps(word: str) -> bool:
    """Whether two occurrences of ``word`` can overlap (a proper border)."""
    return any(word[:k] == word[-k:] for k in range(1, len(word)))


def _like(token: str) -> str:
    escaped = token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _depth(path: str) -> int:
    return path.count("/") + 1


@dataclass(frozen=True)
class _Indexed:
    """One file read outside the write transaction.

    ``doc`` is None when the file did not parse; ``unchanged`` when its digest
    matched the index as it was read.
    """

    key: str
    digest: str
    doc: Document | None
    tags: tuple[str, ...] = ()
    folder: str = ""
    unchanged: bool = False


class ReferenceIndex(Store):
    """Reference chunks (``reference_*`` tables).

    Vault files are read before the write transaction; the transaction then
    applies every change of one sync, comparing digests again.
    """

    lock_name = "reference"

    @staticmethod
    def _delete(conn: Conn, sphere: str, path: str) -> bool:
        conn.execute(
            "DELETE FROM reference_chunk WHERE sphere=%s AND path=%s", (sphere, path)
        )
        cur = conn.execute(
            "DELETE FROM reference_file WHERE sphere=%s AND path=%s", (sphere, path)
        )
        return cur.rowcount > 0

    def _digests(self, sphere: str) -> dict[str, str]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT path, digest FROM reference_file WHERE sphere=%s", (sphere,)
            ).fetchall()
        return {str(row["path"]): str(row["digest"]) for row in rows}

    def index_files(
        self,
        sphere: str,
        root: Path,
        paths: Iterable[str] | None,
        *,
        commit: str | None,
        wiki_folder: str | None,
        mapper: Mapper,
        include: Sequence[str] = (),
    ) -> SyncReport:
        """Index ``paths`` (``None``: clear the sphere and walk ``root``).

        ``mapper(doc_tags, folder)`` returns the tree tags stored for a document.
        """
        full = paths is None
        names = walk(root, wiki_folder, include) if paths is None else list(paths)
        # A full sync clears the sphere first, so nothing counts as unchanged.
        known = {} if full else self._digests(sphere)
        work: list[_Indexed | str] = []  # str: a path to remove
        for raw in names:
            key = normalize_path(raw)
            pure = PurePosixPath(key)
            file = root / raw
            if (
                ".." in pure.parts
                or pure.is_absolute()
                or not indexable(pure, wiki_folder=wiki_folder)
                or file.is_symlink()
                or not file.is_file()
            ):
                work.append(key)
                continue
            data = file.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            if known.get(key) == digest:
                work.append(_Indexed(key, digest, None, unchanged=True))
                continue
            doc = parse(key, data)
            folder = pure.parent.as_posix() if pure.parent.parts else ""
            tags = (
                mapper([mask_secrets(t) for t in doc.tags], folder)
                if doc is not None
                else ()
            )
            work.append(_Indexed(key, digest, doc, tags, folder))
        indexed = skipped = 0
        with self._write() as conn:
            if full:
                conn.execute("DELETE FROM reference_chunk WHERE sphere=%s", (sphere,))
                conn.execute("DELETE FROM reference_file WHERE sphere=%s", (sphere,))
            for item in work:
                if isinstance(item, str):
                    self._delete(conn, sphere, item)
                    skipped += 1
                    continue
                stored = conn.execute(
                    "SELECT digest FROM reference_file WHERE sphere=%s AND path=%s",
                    (sphere, item.key),
                ).fetchone()
                if item.unchanged or (stored and stored["digest"] == item.digest):
                    # Unchanged (a concurrent sync's newer row is kept too).
                    continue
                self._delete(conn, sphere, item.key)
                if item.doc is None:
                    skipped += 1
                    continue
                self._insert(conn, sphere, item)
                conn.execute(
                    "INSERT INTO reference_file (sphere, path, digest)"
                    " VALUES (%s, %s, %s) ON CONFLICT (sphere, path)"
                    " DO UPDATE SET digest=excluded.digest",
                    (sphere, item.key, item.digest),
                )
                indexed += 1
            _set_commit(conn, sphere, commit, self.clock())
            _refresh_stats(conn)
        return SyncReport(sphere, commit, full, indexed, 0, skipped)

    @staticmethod
    def _insert(conn: Conn, sphere: str, item: _Indexed) -> None:
        assert item.doc is not None
        doc = item.doc
        front = json.dumps(_mask_json(doc.frontmatter), ensure_ascii=False)
        links = [mask_secrets(x) for x in doc.links]
        tags = [str(storable(tag)) for tag in item.tags]
        for chunk in doc.chunks:
            heading = str(storable(_mask_links(chunk.heading)))
            body = str(storable(_mask_links(chunk.text)))
            folder = str(storable(item.folder))
            search, token_count = _search_columns(heading, body, " ".join(tags), folder)
            conn.execute(
                "INSERT INTO reference_chunk (sphere, path, heading, ordinal, text,"
                " tags, folder, links, frontmatter, search, token_count)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    sphere,
                    item.key,
                    heading,
                    chunk.ordinal,
                    body,
                    Jsonb(tags),
                    folder,
                    Jsonb(storable(links)),
                    front,
                    search,
                    token_count,
                ),
            )

    def remove(self, sphere: str, paths: Iterable[str]) -> int:
        with self._write() as conn:
            removed = sum(self._delete(conn, sphere, normalize_path(p)) for p in paths)
            _refresh_stats(conn)
        return removed

    def known_paths(self, sphere: str) -> set[str]:
        return set(self._digests(sphere))

    def last_commit(self, sphere: str) -> str | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT last_commit FROM reference_vault_state WHERE sphere=%s",
                (sphere,),
            ).fetchone()
        return None if row is None else row["last_commit"]

    def set_last_commit(self, sphere: str, commit: str | None) -> None:
        """Test hook and repair tool: overwrite the stored commit."""
        with self._write() as conn:
            _set_commit(conn, sphere, commit, self.clock())

    def tree_tags(self, sphere: str) -> set[str]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT DISTINCT jsonb_array_elements_text(tags) AS tag"
                " FROM reference_chunk WHERE sphere=%s",
                (sphere,),
            ).fetchall()
        return {str(row["tag"]) for row in rows}

    def find_references(
        self, tags: Sequence[str], query: str, limit: int = 5
    ) -> list[RefChunk]:
        if not 1 <= limit <= MAX_LIMIT:
            raise ValueError(f"limit must be 1..{MAX_LIMIT}")
        wanted = [
            normalize_path(t).strip("/") for t in tags if normalize_path(t).strip("/")
        ]
        found: dict[tuple[str, str, int], RefChunk] = {}
        with self._snapshot() as conn:
            for chunk in self._by_tag(conn, wanted):
                found.setdefault((chunk.sphere, chunk.path, chunk.ordinal), chunk)
            tokens = _match_tokens(query)
            if tokens:
                for chunk in self._by_text(conn, tokens, limit + len(found)):
                    found.setdefault((chunk.sphere, chunk.path, chunk.ordinal), chunk)
        return list(found.values())[:limit]

    _COLUMNS = (
        "c.sphere, c.path, c.heading, c.ordinal, c.text, c.tags, c.folder,"
        " c.links, (SELECT last_commit FROM reference_vault_state v"
        " WHERE v.sphere=c.sphere) AS last_commit"
    )

    @staticmethod
    def _row(
        row: Mapping[str, Any], score: float, kind: Literal["tag", "fts"]
    ) -> RefChunk:
        return RefChunk(
            str(row["sphere"]),
            str(row["path"]),
            str(row["heading"]),
            int(row["ordinal"]),
            str(row["text"]),
            tuple(row["tags"]),
            str(row["folder"]),
            tuple(row["links"]),
            None if row["last_commit"] is None else str(row["last_commit"]),
            score,
            kind,
        )

    def _by_tag(self, conn: Conn, wanted: list[str]) -> list[RefChunk]:
        if not wanted:
            return []
        rows = conn.execute(
            f"SELECT {self._COLUMNS} FROM reference_chunk c"
            " WHERE c.tags <> '[]'::jsonb ORDER BY c.id"
        ).fetchall()
        ranked: list[tuple[int, str, int, RefChunk]] = []
        for row in rows:
            doc_tags = row["tags"]
            best = max(
                (
                    _depth(p)
                    for p in wanted
                    if any(t == p or t.startswith(p + "/") for t in doc_tags)
                ),
                default=0,
            )
            if best:
                ranked.append(
                    (
                        best,
                        str(row["path"]),
                        int(row["ordinal"]),
                        self._row(row, float(best), "tag"),
                    )
                )
        ranked.sort(key=lambda r: (-r[0], r[1], r[2]))
        return [r[3] for r in ranked]

    def _by_text(self, conn: Conn, tokens: list[str], limit: int) -> list[RefChunk]:
        """Chunks holding any token, best bm25 first (FTS5's formula and order).

        One pass per word finds its chunks and occurrence counts (overlapping
        occurrences are counted with a look-ahead only for words that can
        overlap themselves); corpus totals come from ``reference_stats``.
        """
        rows = conn.execute(
            f"""
            WITH q AS (
                SELECT t.ord, t.tok, t.pat, t.lap
                FROM unnest(%(toks)s::text[], %(pats)s::text[], %(laps)s::bool[])
                     WITH ORDINALITY AS t(tok, pat, lap, ord)
            ),
            totals AS (
                SELECT chunks, tokens FROM reference_stats
                UNION ALL
                SELECT count(*), COALESCE(sum(token_count), 0) FROM reference_chunk
                HAVING NOT EXISTS (SELECT 1 FROM reference_stats)
            ),
            stats AS (
                SELECT chunks::float8 AS n,
                       tokens::float8 / greatest(chunks, 1)::float8 AS avgdl
                FROM totals
            ),
            m AS MATERIALIZED (
                SELECT q.ord, c.id, c.token_count,
                       CASE WHEN q.lap
                            THEN regexp_count(c.search, '(?=' || q.tok || ')')
                            ELSE (length(c.search)
                                  - length(replace(c.search, q.tok, '')))
                                 / length(q.tok)
                       END::float8 AS f
                FROM q JOIN reference_chunk c ON c.search LIKE q.pat
            ),
            idf AS MATERIALIZED (
                SELECT h.ord,
                       CASE WHEN w.v > 0 THEN w.v ELSE 1e-6::float8 END AS w
                FROM (
                    SELECT m.ord, count(*)::float8 AS hit FROM m GROUP BY m.ord
                ) h
                CROSS JOIN stats
                CROSS JOIN LATERAL (
                    SELECT ln((stats.n - h.hit + 0.5::float8) / (h.hit + 0.5::float8))
                        AS v
                ) w
            ),
            scored AS (
                SELECT m.id, sum(
                    idf.w * (
                        (m.f * ({_K1}::float8 + 1.0::float8))
                        / (m.f + {_K1}::float8 * (
                            (1::float8 - {_B}::float8)
                            + {_B}::float8 * m.token_count::float8 / stats.avgdl
                        ))
                    ) ORDER BY m.ord
                ) AS score
                FROM m JOIN idf ON idf.ord = m.ord
                CROSS JOIN stats
                GROUP BY m.id
            )
            SELECT {self._COLUMNS}, -s.score AS rank
            FROM scored s JOIN reference_chunk c ON c.id = s.id
            ORDER BY rank, c.path COLLATE "C", c.ordinal
            LIMIT %(limit)s
            """,
            {
                "toks": tokens,
                "pats": [_like(token) for token in tokens],
                "laps": [_self_overlaps(token) for token in tokens],
                "limit": limit,
            },
        ).fetchall()
        return [self._row(row, -float(row["rank"]), "fts") for row in rows]


def _refresh_stats(conn: Conn) -> None:
    """Store the bm25 corpus totals in the transaction that changed chunks."""
    conn.execute(
        "INSERT INTO reference_stats (chunks, tokens)"
        " SELECT count(*), COALESCE(sum(token_count), 0) FROM reference_chunk"
        " ON CONFLICT (singleton) DO UPDATE"
        " SET chunks=excluded.chunks, tokens=excluded.tokens"
    )


def _set_commit(conn: Conn, sphere: str, commit: str | None, at: object) -> None:
    conn.execute(
        "INSERT INTO reference_vault_state (sphere, last_commit, indexed_at)"
        " VALUES (%s, %s, %s) ON CONFLICT (sphere) DO UPDATE"
        " SET last_commit=excluded.last_commit, indexed_at=excluded.indexed_at",
        (sphere, commit, at),
    )


def find_references(
    database: Database | UnitOfWork, tags: Sequence[str], query: str, limit: int = 5
) -> list[RefChunk]:
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be 1..{MAX_LIMIT}")
    return ReferenceIndex(database).find_references(tags, query, limit)
