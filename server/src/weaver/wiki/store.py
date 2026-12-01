"""Protected wiki pages and durable human edit delivery."""

import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import unicodedata
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import JsonValue

from weaver.db.database import Database, UnitOfWork
from weaver.db.store import Store
from weaver.wiki.document import HUMAN_KEYS, NOTICE, readable_links, with_memo
from weaver.wiki.home import PAGE_TABLES, WikiBindingChanged, dump_tables
from weaver.wiki.links import rewrite_links

HASH_KEY = "weaver_content_sha256"

# Obsidian's timestamp plugins update these fields without changing the page.
# Ignore trailing horizontal whitespace and repeated blank lines too: linters
# routinely rewrite those on save, but indentation and nonblank text matter.
# This also ignores Markdown hard-break spaces and blank lines inside code blocks.
EDITOR_METADATA_KEYS = frozenset({"updated", "created"})


def _editor_normalized(data: bytes) -> str | None:
    try:
        lines = data.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return None
    if lines and lines[0] == "---":
        try:
            end = lines.index("---", 1)
        except ValueError:
            return None
        header = lines[1:end]
        filtered = []
        skip = False
        for line in header:
            if line and not line[0].isspace():
                key, sep, _ = line.partition(":")
                skip = bool(sep and key in EDITOR_METADATA_KEYS)
            if not skip:
                filtered.append(line)
        lines = (
            ["---", *filtered, "---"] if any(line.strip() for line in filtered) else []
        ) + lines[end + 1 :]
    normalized: list[str] = []
    for line in lines:
        line = line.rstrip(" \t")
        if line or not normalized or normalized[-1]:
            normalized.append(line)
    while normalized and not normalized[-1]:
        normalized.pop()
    return "\n".join(normalized)


def normalize_path(path: str) -> str:
    """Canonical spelling for wiki keys, git paths, and links."""
    return unicodedata.normalize("NFC", path)


def _disk_child(parent: Path, name: str) -> Path:
    """Resolve existing decomposed names on normalization-sensitive filesystems."""
    target = parent / name
    if target.exists() or target.is_symlink() or not parent.is_dir():
        return target
    matches = [p for p in parent.iterdir() if normalize_path(p.name) == name]
    if len(matches) > 1:
        raise ValueError("ambiguous normalized wiki path")
    return matches[0] if matches else target


def _without_comment(text: str) -> str:
    """Strip YAML comments while respecting doubled quotes and JSON escapes."""
    quote: str | None = None
    i = 0
    while i < len(text):
        char = text[i]
        if quote is not None:
            if char == "\\" and quote == '"':
                i += 2
                continue
            if char == quote:
                if quote == "'" and text[i : i + 2] == "''":
                    i += 2
                    continue
                quote = None
        elif char == "#" and (i == 0 or text[i - 1].isspace()):
            return text[:i].strip()
        elif char in ("'", '"') and (
            i == 0 or text[i - 1].isspace() or text[i - 1] in "[,"
        ):
            quote = char
        i += 1
    if quote is not None:
        raise ValueError("unclosed quote")
    return text.strip()


def _scalar(text: str) -> JsonValue:
    text = _without_comment(text.strip())
    if not text or text in ("null", "Null", "NULL", "~"):
        return None
    if text.startswith("'"):
        if re.fullmatch(r"'(?:[^']|'')*'", text) is None:
            raise ValueError("unsupported quoted scalar")
        return text[1:-1].replace("''", "'")
    if text in ("true", "True", "TRUE", "false", "False", "FALSE"):
        return text.lower() == "true"
    if text.startswith(('"', "[")):
        value: JsonValue = json.loads(text)
        if isinstance(value, list) and any(
            isinstance(item, (dict, list)) for item in value
        ):
            raise ValueError("unsupported nested value")
        return value
    if (
        text.startswith(("{", "|", ">", "&", "*", "!", "- ", "? ", "@", "`", "%"))
        or text
        in (
            "-",
            "?",
            "yes",
            "Yes",
            "YES",
            "no",
            "No",
            "NO",
            "on",
            "On",
            "ON",
            "off",
            "Off",
            "OFF",
        )
        or re.search(r":(?:\s|$)", text)
        or any(char in text for char in "[]{}")
    ):
        raise ValueError("unsupported scalar")
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)", text):
        return int(text)
    # Other YAML numeric spellings and implicit booleans are outside this
    # dialect. Reject them rather than turning a typed value into human text.
    if re.fullmatch(
        r"[-+]?(?:0[xob][0-9a-f_]+|[0-9][0-9_]*(?:\.[0-9_]*)?"
        r"(?::[0-9_]+(?:\.[0-9_]*)?)*(?:e[-+]?[0-9]+)?|"
        r"\.[0-9]+(?:e[-+]?[0-9]+)?|\.inf|\.nan)",
        text,
        re.IGNORECASE,
    ):
        raise ValueError("unsupported scalar type")
    return text


class HumanEditPending(Exception):
    """A page changed or is too recent to safely overwrite."""

    def __init__(self, path: str, *, ready_at: float | None = None) -> None:
        super().__init__(path)
        self.ready_at = ready_at


@dataclass(frozen=True)
class HumanEdit:
    """A committed change awaiting acknowledgement by its consumer."""

    path: str
    base_rev: str
    new_rev: str
    diff: str
    frontmatter_before: dict[str, JsonValue]
    frontmatter_after: dict[str, JsonValue]
    detected_at: float | None = None
    settled_at: float | None = None
    body_before: str | None = None
    body_after: str | None = None


@dataclass(frozen=True)
class WikiEditState:
    path: str
    base_rev: str
    detected_at: float | None
    ready_at: float | None
    edit: HumanEdit | None
    before: dict[str, JsonValue]
    after: dict[str, JsonValue]


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _properties(data: bytes) -> dict[str, JsonValue]:
    text = data.decode("utf-8")
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        return {}
    result: dict[str, JsonValue] = {}
    current: str | None = None
    sequence_allowed = False
    sequence_indent: int | None = None
    for line in lines[1:]:
        if line == "---":
            return result
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if stripped == "-" or stripped.startswith("- "):
            if (
                current is None
                or not sequence_allowed
                or (sequence_indent is not None and indent != sequence_indent)
            ):
                raise ValueError("invalid block sequence")
            sequence_indent = indent
            item = _scalar(stripped[1:])
            if isinstance(item, (list, dict)):
                raise ValueError("nested frontmatter")
            value = result[current]
            if value is None:
                value = []
                result[current] = value
            assert isinstance(value, list)
            value.append(item)
            continue
        key, sep, value = line.partition(":")
        if (
            indent
            or not sep
            or not re.fullmatch(r"[A-Za-z_][\w-]*", key)
            or key in result
        ):
            raise ValueError("invalid flat frontmatter")
        current = key
        sequence_allowed = not value.strip() or value.lstrip().startswith("#")
        sequence_indent = None
        if key == HASH_KEY and re.fullmatch(r"[0-9a-f]{64}", value.strip()):
            # SHA-256 is text even when a generated value resembles YAML's
            # binary/scientific numeric spellings (for example, 0b...).
            result[key] = value.strip()
        elif key == "schedule" and value.strip().startswith("{"):
            parsed = json.loads(value)
            if not isinstance(parsed, dict) or any(
                isinstance(v, (dict, list)) for v in parsed.values()
            ):
                raise ValueError("invalid schedule frontmatter")
            result[key] = parsed
        else:
            result[key] = _scalar(value)
    raise ValueError("unclosed frontmatter")


def _render(properties: dict[str, JsonValue], body: str) -> bytes:
    lines = ["---"]
    for key, value in properties.items():
        if key == HASH_KEY:
            continue
        if not re.fullmatch(r"[A-Za-z_][\w-]*", key):
            raise ValueError("invalid frontmatter key")
        if (isinstance(value, dict) and key != "schedule") or (
            isinstance(value, list) and any(isinstance(v, (list, dict)) for v in value)
        ):
            raise ValueError("frontmatter must be flat")
        lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    unsigned = ("\n".join([*lines, "---", body]).rstrip("\n") + "\n").encode()
    lines.append(f"{HASH_KEY}: {_hash(unsigned)}")
    return ("\n".join([*lines, "---", body]).rstrip("\n") + "\n").encode()


_REBIND_MESSAGE = "Wiki 위치가 바뀌었습니다: weaver wiki-rebind --backup DIR --yes"

_PAGE_COLUMNS = "path, content, rev, readonly, candidate, since, mtime"
_NEXT_VERSION = "nextval('wiki_page_version')"
_UPSERT_PAGE = (
    "INSERT INTO wiki_page (path, content, rev, readonly) VALUES (%s, %s, %s, %s)"
    " ON CONFLICT (path) DO UPDATE SET content=excluded.content, rev=excluded.rev,"
    " readonly=excluded.readonly, candidate=NULL, since=NULL, mtime=NULL,"
    f" version={_NEXT_VERSION}"
)

type Statement = tuple[str, tuple[object, ...]]


@dataclass(frozen=True)
class PageRow:
    """A page's committed baseline and the human edit being observed."""

    path: str
    content: bytes
    rev: str
    readonly: bool
    candidate: str | None
    since: float | None
    mtime: float | None


def _page(row: Mapping[str, Any]) -> PageRow:
    return PageRow(
        str(row["path"]),
        bytes(row["content"]),
        str(row["rev"]),
        bool(row["readonly"]),
        row["candidate"],
        row["since"],
        row["mtime"],
    )


class WikiPages(Store):
    """Page baselines, identities and human edit delivery (``wiki_page*``, ``wiki_*_edit``).

    Git commits and vault writes happen outside these transactions; callers
    commit to git first and record the result here, as they did before.
    """

    lock_name = "wiki"

    def binding(self) -> tuple[str, str] | None:
        with self._read() as conn:
            row = conn.execute("SELECT vault, folder FROM wiki_binding").fetchone()
        return None if row is None else (str(row["vault"]), str(row["folder"]))

    def adopt(self, vault: str, folder: str) -> tuple[str, str]:
        """Record the binding unless one exists; return the stored binding."""
        with self._write() as conn:
            conn.execute(
                "INSERT INTO wiki_binding (vault, folder) VALUES (%s, %s)"
                " ON CONFLICT DO NOTHING",
                (vault, folder),
            )
            row = conn.execute("SELECT vault, folder FROM wiki_binding").fetchone()
        assert row is not None
        return str(row["vault"]), str(row["folder"])

    def normalize(self) -> None:
        """Repair legacy rows: page identities, NFC paths, non-Markdown pages.

        Keeps an existing canonical baseline; legacy aliases never become new
        human edits. Safe to repeat.
        """
        with self._write() as conn:
            for row in conn.execute("SELECT path, content FROM wiki_page").fetchall():
                stored_path = str(row["path"])
                try:
                    identity = _properties(bytes(row["content"])).get("weaver")
                except (ValueError, UnicodeError):
                    identity = None
                if not isinstance(identity, str) or not re.fullmatch(
                    r"[0-9a-f]{24}", identity
                ):
                    identity = _hash(normalize_path(stored_path).encode())[:24]
                conn.execute(
                    "INSERT INTO wiki_page_id (path, id) VALUES (%s, %s)"
                    " ON CONFLICT DO NOTHING",
                    (normalize_path(stored_path), identity),
                )
            for row in conn.execute(
                'SELECT path FROM wiki_page ORDER BY path COLLATE "C"'
            ).fetchall():
                path = str(row["path"])
                if Path(path).suffix != ".md":
                    conn.execute("DELETE FROM wiki_page WHERE path=%s", (path,))
                    continue
                canonical = normalize_path(path)
                if path != canonical:
                    conn.execute(
                        f"UPDATE wiki_page SET path=%s, version={_NEXT_VERSION}"
                        " WHERE path=%s AND NOT EXISTS"
                        " (SELECT 1 FROM wiki_page WHERE path=%s)",
                        (canonical, path, canonical),
                    )
                    conn.execute("DELETE FROM wiki_page WHERE path=%s", (path,))
            for table in ("wiki_pending_edit", "wiki_human_edit"):
                for row in conn.execute(
                    f"SELECT rev, payload FROM {table} ORDER BY row_id"
                ).fetchall():
                    edit = json.loads(row["payload"])
                    if Path(edit["path"]).suffix != ".md":
                        conn.execute(f"DELETE FROM {table} WHERE rev=%s", (row["rev"],))
                        continue
                    if edit["path"] != normalize_path(edit["path"]):
                        edit["path"] = normalize_path(edit["path"])
                        conn.execute(
                            f"UPDATE {table} SET payload=%s WHERE rev=%s",
                            (json.dumps(edit, ensure_ascii=False), row["rev"]),
                        )
            conn.execute(
                "INSERT INTO wiki_human_edit (rev, payload) SELECT rev, payload"
                " FROM wiki_pending_edit ORDER BY row_id ON CONFLICT DO NOTHING"
            )

    def page_id(self, path: str) -> str | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT id FROM wiki_page_id WHERE path=%s", (path,)
            ).fetchone()
        return None if row is None else str(row["id"])

    def path_of(self, identity: str) -> str | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT path FROM wiki_page_id WHERE id=%s", (identity,)
            ).fetchone()
        return None if row is None else str(row["path"])

    def known(self, path: str) -> bool:
        """Whether the page has both an identity and a baseline."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT 1 FROM wiki_page_id JOIN wiki_page USING (path) WHERE path=%s",
                (path,),
            ).fetchone()
        return row is not None

    def get(self, path: str) -> PageRow | None:
        with self._read() as conn:
            row = conn.execute(
                f"SELECT {_PAGE_COLUMNS} FROM wiki_page WHERE path=%s", (path,)
            ).fetchone()
        return None if row is None else _page(row)

    def rows(self, *, readonly: bool | None = None) -> list[PageRow]:
        where = "" if readonly is None else " WHERE readonly=%s"
        with self._read() as conn:
            rows = conn.execute(
                f"SELECT {_PAGE_COLUMNS} FROM wiki_page{where}"
                ' ORDER BY path COLLATE "C"',
                () if readonly is None else (readonly,),
            ).fetchall()
        return [_page(row) for row in rows]

    def version(self) -> tuple[int, int]:
        """(count, max version): changes whenever any page row changes."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT count(*) AS n, COALESCE(max(version), 0) AS v FROM wiki_page"
            ).fetchone()
        assert row is not None
        return int(row["n"]), int(row["v"])

    def put_page_id(self, path: str, identity: str, *, replace: bool) -> None:
        """Record an identity; ``replace`` drops rows holding either key first."""
        with self._write() as conn:
            if replace:
                conn.execute(
                    "DELETE FROM wiki_page_id WHERE path=%s OR id=%s",
                    (path, identity),
                )
            conn.execute(
                "INSERT INTO wiki_page_id (path, id) VALUES (%s, %s)"
                " ON CONFLICT DO NOTHING",
                (path, identity),
            )

    def put(self, path: str, data: bytes, rev: str, *, readonly: bool) -> None:
        """Record a committed baseline and clear any observed edit."""
        with self._write() as conn:
            conn.execute(_UPSERT_PAGE, (path, data, rev, readonly))

    def move(self, old: str, path: str, identity: str, rev: str) -> None:
        """Move a page whose file was renamed, with its undelivered edits."""
        with self._write() as conn:
            conn.execute("DELETE FROM wiki_page_id WHERE path=%s", (old,))
            conn.execute(
                "DELETE FROM wiki_page_id WHERE path=%s OR id=%s", (path, identity)
            )
            conn.execute(
                "INSERT INTO wiki_page_id (path, id) VALUES (%s, %s)", (path, identity)
            )
            conn.execute(
                "UPDATE wiki_page SET path=%s, rev=%s, mtime=NULL,"
                f" version={_NEXT_VERSION} WHERE path=%s",
                (path, rev, old),
            )
            for table in ("wiki_pending_edit", "wiki_human_edit"):
                for row in conn.execute(
                    f"SELECT rev, payload FROM {table} ORDER BY row_id"
                ).fetchall():
                    value = json.loads(row["payload"])
                    if value["path"] == old:
                        value["path"] = path
                        conn.execute(
                            f"UPDATE {table} SET payload=%s WHERE rev=%s",
                            (json.dumps(value, ensure_ascii=False), row["rev"]),
                        )

    def forget(self, path: str) -> None:
        with self._write() as conn:
            conn.execute("DELETE FROM wiki_page WHERE path=%s", (path,))

    def apply(self, statements: list[Statement]) -> None:
        """Run a scan's recorded changes as one transaction."""
        if not statements:
            return
        with self._write() as conn:
            for query, params in statements:
                conn.execute(query, params)

    def pending(self) -> list[HumanEdit]:
        """Confirmed edits not yet acknowledged, in delivery order."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT payload FROM wiki_pending_edit ORDER BY row_id"
            ).fetchall()
        return [HumanEdit(**json.loads(row["payload"])) for row in rows]

    def edit_states(self) -> tuple[list[HumanEdit], list[PageRow]]:
        """Edit history and current candidates at one point in time."""
        with self._snapshot() as conn:
            history = conn.execute(
                "SELECT payload FROM wiki_human_edit ORDER BY row_id"
            ).fetchall()
            candidates = conn.execute(
                f"SELECT {_PAGE_COLUMNS} FROM wiki_page"
                " WHERE candidate IS NOT NULL AND NOT readonly"
                ' ORDER BY path COLLATE "C"'
            ).fetchall()
        return (
            [HumanEdit(**json.loads(row["payload"])) for row in history],
            [_page(row) for row in candidates],
        )

    def has_edit(self, path: str) -> bool:
        """Whether any pending or delivered human edit names ``path``."""
        with self._snapshot() as conn:
            for table in ("wiki_pending_edit", "wiki_human_edit"):
                for row in conn.execute(f"SELECT payload FROM {table}").fetchall():
                    if json.loads(row["payload"]).get("path") == path:
                        return True
        return False

    def delivered(self, rev: str) -> bool:
        """Whether a human edit with this revision was ever recorded."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT 1 FROM wiki_human_edit WHERE rev=%s", (rev,)
            ).fetchone()
        return row is not None

    def acknowledge(self, rev: str) -> None:
        with self._write() as conn:
            conn.execute("DELETE FROM wiki_pending_edit WHERE rev=%s", (rev,))

    def dump(self, directory: Path) -> None:
        """Copy every page table into ``directory`` (a reviewable backup)."""
        with self._snapshot() as conn:
            dump_tables(conn, PAGE_TABLES, directory)


class WikiStore:
    _readonly: bool = False
    """Manage pages rooted under a vault, with history outside that vault.

    ``clock`` returns Unix seconds; ``settle_seconds`` controls the quiet period.
    Paths are relative to the wiki root. A write returns the resulting file hash.
    Git history and private metadata live in ``state_root/wiki.git``; page
    baselines and edit delivery in PostgreSQL (``WikiPages``).
    """

    def __init__(
        self,
        database: Database | UnitOfWork,
        vault: Path,
        state_root: Path,
        *,
        wiki_root: str = "Weaver",
        settle_seconds: float = 1800,
        clock: Callable[[], float] = time.time,
    ) -> None:
        relative_root = Path(normalize_path(wiki_root))
        if (
            relative_root.is_absolute()
            or not relative_root.parts
            or any(
                part in (".", "..") or part.startswith(".")
                for part in relative_root.parts
            )
        ):
            raise ValueError("invalid wiki root")
        self.vault = vault
        self.root = vault
        for part in relative_root.parts:
            self.root = _disk_child(self.root, part)
            if self.root.is_symlink():
                raise ValueError("symlink in wiki root")
            self.root.mkdir(exist_ok=True, parents=True)
        if self.root.is_symlink() or not self.root.is_dir():
            raise ValueError("invalid wiki root")
        state_root.mkdir(parents=True, exist_ok=True)
        if state_root.resolve().is_relative_to(vault.resolve()):
            raise ValueError("state root must be outside vault")
        self.state_root = state_root
        self.git_dir = state_root / "wiki.git"
        self.clock = clock
        self.settle_seconds = settle_seconds
        self.pages = WikiPages(database)
        if not self.git_dir.exists():
            subprocess.run(
                ["git", "init", "--bare", str(self.git_dir)],
                check=True,
                capture_output=True,
            )
        if subprocess.run(
            ["git", "--git-dir", str(self.git_dir), "rev-parse", "--verify", "HEAD"],
            capture_output=True,
        ).returncode:
            self._git("commit", "--allow-empty", "-m", "initialize wiki")
        self._check_binding(relative_root.as_posix())
        self.pages.normalize()

    def _check_binding(self, folder: str) -> None:
        """Adopt or verify the vault/folder this state belongs to."""
        current = (str(self.vault.resolve()), folder)
        recorded = self.pages.binding()
        if recorded is None:
            paths = [row.path for row in self.pages.rows()]
            if any(not (self.root / path).exists() for path in paths):
                raise WikiBindingChanged(_REBIND_MESSAGE)
            recorded = self.pages.adopt(*current)
        if recorded != current:
            raise WikiBindingChanged(_REBIND_MESSAGE)

    @classmethod
    def open_readonly(
        cls,
        database: Database | UnitOfWork,
        vault: Path,
        state_root: Path,
        *,
        wiki_root: str = "Weaver",
    ) -> "WikiStore":
        store = cls.__new__(cls)
        store.vault, store.root = vault, vault / wiki_root
        store.state_root = state_root
        store.git_dir = state_root / "wiki.git"
        store.pages = WikiPages(database)
        store.clock, store.settle_seconds = time.time, 0
        store._readonly = True
        return store

    def page_id(self, path: str) -> str:
        identity = self.pages.page_id(normalize_path(path))
        return identity or _hash(normalize_path(path).encode())[:24]

    def bootstrap(self, path: str, body: str) -> None:
        if not path.startswith("pages/") or self.metadata(path).get("sections"):
            return
        from weaver.wiki.selection import section_map

        mapping = section_map(body, [], {})
        for data in mapping.values():
            if isinstance(data, dict):
                data["status"] = "미분류"
        self.write_metadata(
            path, {"sections": json.loads(json.dumps(mapping)), "thread_ids": []}
        )

    def _discover_identity(self, path: str) -> bool:
        if not path.startswith("pages/"):
            return False
        props, body, digest = self.read(path)
        if self.pages.known(path):
            self.bootstrap(path, body)
            return False
        identity = props.get("weaver")
        if not isinstance(identity, str):
            self.bootstrap(path, body)
            return False
        old = self.pages.path_of(identity)
        if old is None:
            # Existing v1 metadata used path-derived IDs.
            old = next(
                (
                    row.path
                    for row in self.pages.rows()
                    if _properties(row.content).get("weaver") == identity
                ),
                None,
            )
        if old and old != path and not self._path(old).exists():
            baseline = self.pages.get(old)
            assert baseline is not None
            self._commit(old, None, "weaver", "move wiki page")
            rev = self._commit(path, baseline.content, "weaver", "move wiki page")
            self.pages.move(old, path, identity, rev)
            # Read the old object directly; metadata() deliberately rejects
            # documents belonging to another path.
            raw = self._git("show", f"HEAD:meta/{identity}.json")
            values = json.loads(raw)
            self.write_metadata(path, values | {"path": path})
            return True
        if old and old != path:
            identity = uuid.uuid4().hex[:24]
            self.pages.put_page_id(path, identity, replace=True)
            data, _ = self.render(
                path, {k: v for k, v in props.items() if k in HUMAN_KEYS}, body
            )
            self._replace(path, data, digest)
            rev = self._commit(path, data, "weaver", "assign copied page identity")
            self.pages.put(path, data, rev, readonly=False)
            self.bootstrap(path, body)
            return True
        self.pages.put_page_id(path, identity, replace=False)
        self.bootstrap(path, body)
        return False

    def _path(self, path: str) -> Path:
        relative = Path(normalize_path(path))
        if (
            relative.is_absolute()
            or not relative.parts
            or any(
                p in (".", "..")
                or p.startswith(".")
                or p.endswith(("~", ".tmp", ".swp"))
                for p in relative.parts
            )
        ):
            raise ValueError("invalid wiki path")
        current = self.root
        if current.is_symlink():
            raise ValueError("symlink root")
        for part in relative.parts:
            current = _disk_child(current, part)
            if current.is_symlink():
                raise ValueError("symlink in path")
        return current

    def _git(self, *args: str, author: str = "weaver") -> str:
        env = os.environ.copy()
        env.update(
            GIT_AUTHOR_NAME=author,
            GIT_AUTHOR_EMAIL=f"{author}@localhost",
            GIT_COMMITTER_NAME=author,
            GIT_COMMITTER_EMAIL=f"{author}@localhost",
        )
        return subprocess.run(
            [
                "git",
                "--git-dir",
                str(self.git_dir),
                "--work-tree",
                str(self.root),
                *args,
            ],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def _commit(self, path: str, data: bytes | None, author: str, message: str) -> str:
        path = normalize_path(path)
        # Commit the bytes that were verified, never a later version read by git.
        env = os.environ.copy()
        env.update(
            GIT_AUTHOR_NAME=author,
            GIT_AUTHOR_EMAIL=f"{author}@localhost",
            GIT_COMMITTER_NAME=author,
            GIT_COMMITTER_EMAIL=f"{author}@localhost",
        )
        with tempfile.TemporaryDirectory(dir=self.git_dir) as directory:
            env["GIT_INDEX_FILE"] = str(Path(directory) / "index")
            command = [
                "git",
                "--git-dir",
                str(self.git_dir),
                "--work-tree",
                str(self.root),
            ]

            def run(*args: str, input_data: bytes | None = None) -> str:
                return (
                    subprocess.run(
                        [*command, *args],
                        input=input_data,
                        env=env,
                        check=True,
                        capture_output=True,
                    )
                    .stdout.decode()
                    .strip()
                )

            run("read-tree", "HEAD")
            if data is None:
                run("update-index", "--force-remove", "--", path)
            else:
                blob = run("hash-object", "-w", "--stdin", input_data=data)
                run("update-index", "--add", "--cacheinfo", "100644", blob, path)
            run("commit", "--allow-empty", "-m", message)
            return run("rev-parse", "HEAD")

    def _before_replace(self) -> None:
        pass

    def _replace(self, path: str, data: bytes, expected: str | None) -> None:
        target = self._path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".weaver-", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            self._before_replace()
            target = self._path(path)
            actual = _hash(target.read_bytes()) if target.exists() else None
            if actual != expected:
                raise HumanEditPending(path)
            os.replace(name, target)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def read(self, path: str) -> tuple[dict[str, JsonValue], str, str]:
        """Return frontmatter, body, and the current full-file hash."""
        data = self._path(path).read_bytes()
        properties = _properties(data)
        text = data.decode("utf-8")
        body = text.split("\n---\n", 1)[1] if text.startswith("---\n") else text
        return properties, body, _hash(data)

    def is_tracked_version(self, path: str, digest: str) -> bool:
        """Whether the hash matches the latest recorded version of this page."""
        path = normalize_path(path)
        self._path(path)
        row = self.pages.get(path)
        return row is not None and _hash(row.content) == digest

    def check_write(self, path: str, base_hash: str | None) -> None:
        """Check hash and quiet period before expensive generation.

        This is advisory: write checks again because the file may change meanwhile.
        """
        path = normalize_path(path)
        target = self._path(path)
        current = target.read_bytes() if target.exists() else None
        if (None if current is None else _hash(current)) != base_hash:
            raise HumanEditPending(path)
        if (
            current is not None
            and self.clock() - target.stat().st_mtime < self.settle_seconds
        ):
            raise HumanEditPending(
                path, ready_at=target.stat().st_mtime + self.settle_seconds
            )

    def render(
        self,
        path: str,
        frontmatter: dict[str, JsonValue],
        body: str,
        *,
        readonly: bool = False,
        memo_source: str | None = None,
    ) -> tuple[bytes, dict[str, JsonValue]]:
        """Preview exactly the bytes a write would publish, without mutations."""
        path = normalize_path(path)
        try:
            _, previous, _ = self.read(path)
        except FileNotFoundError:
            previous = ""
        if memo_source is not None:
            previous = memo_source
        if path.startswith("pages/"):
            key = self.page_id(path)
            private = {
                k: v
                for k, v in frontmatter.items()
                if k not in HUMAN_KEYS and k not in ("weaver", HASH_KEY)
            }
            # Metadata never comes from a person's altered connection key.
            props = {
                k: v
                for k, v in frontmatter.items()
                if k in HUMAN_KEYS and v not in (None, "", [], {})
            }
            props["weaver"] = key
            body = with_memo(readable_links(body), previous)
            # Pages have no embedded hash; the committed baseline is authoritative.
            data = (
                "---\n"
                + "\n".join(
                    f"{k}: {json.dumps(v, ensure_ascii=False)}"
                    for k, v in props.items()
                )
                + "\n---\n"
                + body
            ).encode()
        elif readonly and (
            path.startswith("Digest/")
            or path in ("열린 요청.md", "다가오는 마감.md", "사람별 연락.md")
        ):
            private = {
                key: value
                for key, value in frontmatter.items()
                if key not in HUMAN_KEYS and key not in ("weaver", HASH_KEY)
            }
            props = {
                key: value
                for key, value in frontmatter.items()
                if key in HUMAN_KEYS and value not in (None, "", [], {})
            }
            if not body.startswith(NOTICE):
                body = NOTICE + body
            body = readable_links(body)
            header = (
                "---\n"
                + "\n".join(
                    f"{key}: {json.dumps(value, ensure_ascii=False)}"
                    for key, value in props.items()
                )
                + "\n---\n"
                if props
                else ""
            )
            data = (header + body.rstrip("\n") + "\n").encode()
        else:
            private = {}
            data = _render(frontmatter, body)
        return data, private

    def write(
        self,
        path: str,
        frontmatter: dict[str, JsonValue],
        body: str,
        base_hash: str | None,
        *,
        metadata: str = "wiki update",
        readonly: bool = False,
        memo_source: str | None = None,
    ) -> str:
        """Write and commit a page if its hash and quiet period permit it."""
        path = normalize_path(path)
        self.check_write(path, base_hash)
        data, private = self.render(
            path, frontmatter, body, readonly=readonly, memo_source=memo_source
        )
        self._replace(path, data, base_hash)
        rev = self._commit(path, data, "weaver", metadata)
        self.pages.put(path, data, rev, readonly=readonly)
        if (
            path.startswith("pages/")
            or readonly
            and (
                path.startswith("Digest/")
                or path in ("열린 요청.md", "다가오는 마감.md", "사람별 연락.md")
            )
        ):
            self.write_metadata(path, private | {"hash": _hash(data)})
        return _hash(data)

    def metadata(self, path: str) -> dict[str, JsonValue]:
        """Read private page metadata from the bare Git repository only."""
        key = self.page_id(path)
        entry = self._git("ls-tree", "HEAD", "--", f"meta/{key}.json")
        if not entry:
            return {}
        raw = self._git("show", f"HEAD:meta/{key}.json")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("invalid wiki metadata")
        return value if value.get("path") == normalize_path(path) else {}

    def write_metadata(self, path: str, values: dict[str, JsonValue]) -> None:
        """Commit a private metadata document without creating a vault file."""
        key = self.page_id(path)
        current = self.metadata(path)
        self.pages.put_page_id(normalize_path(path), key, replace=False)
        updated = current | values | {"id": key, "path": normalize_path(path)}
        if updated != current:
            self._commit(
                f"meta/{key}.json",
                json.dumps(updated, ensure_ascii=False, sort_keys=True).encode(),
                "weaver",
                "wiki metadata",
            )

    def repair_links(self, replacements: Mapping[str, str]) -> int:
        """Repair committed pages only; pending human edits are never absorbed."""
        repaired = 0
        for row in self.pages.rows():
            path = row.path
            try:
                props, body, base = self.read(path)
                if base != _hash(row.content):
                    continue
                updated = rewrite_links(body, replacements)
                if updated == body:
                    continue
                self.write(
                    path,
                    props,
                    updated,
                    base,
                    readonly=row.readonly,
                    metadata="repair source links",
                )
                repaired += 1
            except (FileNotFoundError, HumanEditPending):
                continue
        return repaired

    def retire_summary(self, path: str, expected: str) -> None:
        """Remove a superseded source copy from disk and restoration state."""
        path = unicodedata.normalize("NFC", path)
        if not path.startswith(("summaries/", "Digest/")):
            raise ValueError("only generated summaries and digests can be retired")
        row = self.pages.get(path)
        if row is not None and (not row.readonly or _hash(row.content) != expected):
            raise HumanEditPending(path)
        target = self._path(path)
        if _hash(target.read_bytes()) != expected:
            raise HumanEditPending(path)
        self._commit(path, None, "weaver", "retire duplicate source summary")
        # Forget before unlinking so an interrupted cleanup cannot resurrect it.
        self.pages.forget(path)
        if _hash(target.read_bytes()) != expected:
            raise HumanEditPending(path)
        target.unlink()

    def retire_page(self, path: str, expected: str) -> None:
        """Remove a generated page or index Weaver wrote and nobody edited."""
        path = unicodedata.normalize("NFC", path)
        if not (path.startswith("pages/") or path in ("index.md", "log.md")):
            raise ValueError("only generated pages can be retired")
        row = self.pages.get(path)
        if row is None or _hash(row.content) != expected:
            raise HumanEditPending(path)
        target = self._path(path)
        if _hash(target.read_bytes()) != expected:
            raise HumanEditPending(path)
        self._commit(path, None, "weaver", "retire superseded wiki page")
        # Forget before unlinking so an interrupted cleanup cannot resurrect it.
        self.pages.forget(path)
        if _hash(target.read_bytes()) != expected:
            raise HumanEditPending(path)
        target.unlink()

    def published_pages(self) -> list[tuple[str, bytes, datetime]]:
        """Committed full-file versions only; pending human edits are not outputs."""
        result = []
        for row in self.pages.rows():
            try:
                target = self._path(row.path)
                if target.is_file() and target.read_bytes() == row.content:
                    result.append(
                        (
                            row.path,
                            row.content,
                            datetime.fromtimestamp(target.stat().st_mtime, UTC),
                        )
                    )
            except (ValueError, OSError):
                continue
        return result

    def baseline_pages(self) -> list[tuple[str, bytes, datetime]]:
        """Last committed bytes of every page whose file still exists.

        Unlike ``published_pages`` this keeps a page with an unsettled human
        edit visible at its committed version, for read-only viewers.
        """
        result = []
        for row in self.pages.rows():
            try:
                target = self._path(row.path)
                if target.is_file():
                    modified = datetime.fromtimestamp(target.stat().st_mtime, UTC)
                    result.append((row.path, row.content, modified))
            except (ValueError, OSError):
                continue
        return result

    def scan(self, now: float) -> list[HumanEdit]:
        """Confirm stable human edits and return all unacknowledged edits.

        Git commits happen while files are examined; every row change of one
        scan is recorded in a single transaction afterwards. When that record
        fails after a human edit was committed, the next scan finds the edit
        at HEAD and delivers it from git (once: a recorded revision is never
        delivered again).
        """
        for file in sorted((self.root / "pages").rglob("*.md")):
            path = normalize_path(file.relative_to(self.root).as_posix())
            try:
                self._discover_identity(path)
            except (ValueError, UnicodeError, FileNotFoundError):
                continue
        rows = self.pages.rows()
        known = {row.path for row in rows}
        changes: list[Statement] = []
        for directory, dirs, files in os.walk(self.root, followlinks=False):
            base = Path(directory)
            dirs[:] = [
                name
                for name in dirs
                if not name.startswith(".") and not (base / name).is_symlink()
            ]
            for name in files:
                if Path(name).suffix != ".md":
                    continue
                path = normalize_path((base / name).relative_to(self.root).as_posix())
                if path in known:
                    continue
                try:
                    target = self._path(path)
                    if target.is_file():
                        head = self._git("rev-parse", "HEAD")
                        changes.append(
                            (
                                "INSERT INTO wiki_page (path, content, rev, readonly)"
                                " VALUES (%s, %s, %s, false) ON CONFLICT DO NOTHING",
                                (path, b"", head),
                            )
                        )
                        rows.append(PageRow(path, b"", head, False, None, None, None))
                        known.add(path)
                except ValueError:
                    continue
        observe = (
            "UPDATE wiki_page SET candidate=%s, since=%s, mtime=%s,"
            f" version={_NEXT_VERSION} WHERE path=%s"
        )
        settle = (
            "UPDATE wiki_page SET content=%s, rev=%s, candidate=NULL, since=NULL,"
            f" mtime=%s, version={_NEXT_VERSION} WHERE path=%s"
        )
        for row in rows:
            path, baseline, base_rev = row.path, row.content, row.rev
            candidate, since, mtime = row.candidate, row.since, row.mtime
            if row.readonly:
                continue
            try:
                target = self._path(path)
                stat = target.stat()
                if not target.is_file():
                    continue
                if candidate is None and stat.st_mtime == mtime:
                    continue
                data = target.read_bytes()
                digest = _hash(data)
                if normalize_path(data.decode("utf-8")) == normalize_path(
                    baseline.decode("utf-8")
                ):
                    changes.append((observe, (None, None, stat.st_mtime, path)))
                elif digest != candidate:
                    changes.append((observe, (digest, now, stat.st_mtime, path)))
                elif (
                    since is not None
                    and now - since >= self.settle_seconds
                    and now - stat.st_mtime >= self.settle_seconds
                ):
                    if _hash(target.read_bytes()) != digest:
                        continue
                    head = self._git("rev-parse", "HEAD")
                    entry = self._git("ls-tree", "-z", head, "--", path)
                    unrecorded: str | None = None
                    if entry:
                        blob = entry.split("\t", 1)[0].split()[2]
                        committed = subprocess.check_output(
                            [
                                "git",
                                "--git-dir",
                                str(self.git_dir),
                                "cat-file",
                                "blob",
                                blob,
                            ]
                        )
                        if normalize_path(committed.decode("utf-8")) == normalize_path(
                            data.decode("utf-8")
                        ):
                            unrecorded = self._unrecorded_human_commit(path, base_rev)
                            if unrecorded is None:
                                changes.append(
                                    (settle, (data, head, stat.st_mtime, path))
                                )
                                continue
                    before, after = _properties(baseline), _properties(data)
                    new_rev = unrecorded or self._commit(
                        path, data, "human", f"human edit: {path}"
                    )
                    diff = self._git("diff", base_rev, new_rev, "--", path)
                    edit = HumanEdit(
                        path,
                        base_rev,
                        new_rev,
                        diff,
                        before,
                        after,
                        since,
                        now,
                        baseline.decode("utf-8").split("\n---\n", 1)[-1]
                        if baseline.startswith(b"---\n")
                        else baseline.decode("utf-8"),
                        data.decode("utf-8").split("\n---\n", 1)[-1]
                        if data.startswith(b"---\n")
                        else data.decode("utf-8"),
                    )
                    payload = json.dumps(asdict(edit), ensure_ascii=False)
                    changes.append((settle, (data, new_rev, stat.st_mtime, path)))
                    for table in ("wiki_pending_edit", "wiki_human_edit"):
                        changes.append(
                            (
                                f"INSERT INTO {table} (rev, payload) VALUES (%s, %s)"
                                " ON CONFLICT DO NOTHING",
                                (new_rev, payload),
                            )
                        )
            except (FileNotFoundError, ValueError, UnicodeDecodeError):
                continue
        self.pages.apply(changes)
        return self.pages.pending()

    def _unrecorded_human_commit(self, path: str, base_rev: str) -> str | None:
        """The human edit commit at HEAD for ``path`` that no row records.

        A scan commits a human edit before it records the rows; if recording
        failed, the file now equals HEAD and the edit would be absorbed as a
        baseline. Return that commit so it is delivered instead.
        """
        last = self._git("log", "-1", "--format=%H%x00%an%x00%s", "HEAD", "--", path)
        if not last:
            return None
        rev, author, subject = last.split("\x00", 2)
        if (
            author != "human"
            or subject != f"human edit: {path}"
            or rev == base_rev
            or self.pages.delivered(rev)
        ):
            return None
        return rev

    def edit_states(self) -> list[WikiEditState]:
        """Read stable edit history and current candidates without advancing delivery."""
        history, candidates = self.pages.edit_states()
        states = [
            WikiEditState(
                edit.path,
                edit.base_rev,
                edit.detected_at,
                None,
                edit,
                edit.frontmatter_before,
                edit.frontmatter_after,
            )
            for edit in history
        ]
        for row in candidates:
            before, after = {}, {}
            ready_at = None
            try:
                before = _properties(row.content)
                target = self._path(row.path)
                after = _properties(target.read_bytes())
                ready_at = (
                    max(row.since or 0, target.stat().st_mtime) + self.settle_seconds
                )
            except (OSError, ValueError, UnicodeDecodeError):
                pass  # Keep the observed edit pending when the file is temporarily unreadable.
            states.append(
                WikiEditState(
                    row.path, row.rev, row.since, ready_at, None, before, after
                )
            )
        return states

    def acknowledge(self, edit: HumanEdit) -> None:
        """Stop delivering a previously confirmed edit; repeated calls are safe."""
        self.pages.acknowledge(edit.new_rev)

    def path_for(self, path: str) -> Path:
        """Absolute file for a wiki-relative path; raises ValueError if unsafe."""
        return self._path(path)

    def readonly_pages(self) -> list[tuple[str, bytes]]:
        """Registered read-only pages with their committed bytes."""
        return [(row.path, row.content) for row in self.pages.rows(readonly=True)]

    def restore_readonly(
        self, on_change: Callable[[str, bytes | None, bytes], bool] | None = None
    ) -> None:
        """Restore registered read-only pages without emitting human edits.

        With ``on_change(path, current, baseline)``, a file modified within the
        settle window is skipped (a person may still be writing), and a False
        return defers that file's restore.
        """
        for path, content in self.readonly_pages():
            try:
                target = self._path(path)
                current = target.read_bytes() if target.exists() else None
                if current == content:
                    continue
                if current is not None:
                    normalized = _editor_normalized(current)
                    if normalized is not None and normalized == _editor_normalized(
                        content
                    ):
                        continue
                if on_change is not None:
                    if (
                        current is not None
                        and self.clock() - target.stat().st_mtime < self.settle_seconds
                    ):
                        continue
                    if not on_change(path, current, content):
                        continue
                self._replace(
                    path, content, None if current is None else _hash(current)
                )
            except (ValueError, HumanEditPending):
                continue
