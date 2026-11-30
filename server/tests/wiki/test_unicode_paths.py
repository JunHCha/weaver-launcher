"""Unicode paths must have one identity regardless of filesystem spelling."""

import json
import os
import unicodedata
from pathlib import Path

import pytest
from server.tests.wiki.sql import rows, run

from weaver.wiki.store import WikiStore

NFC = "한글/계정잠금.md"
NFD = unicodedata.normalize("NFD", NFC)


def test_nfd_file_write_and_real_human_edit(database, tmp_path: Path) -> None:
    now = [10000.0]
    store = WikiStore(
        database, tmp_path / "vault", tmp_path / "state", clock=lambda: now[0]
    )
    disk = store.root / NFD
    disk.parent.mkdir()
    disk.write_text("original")
    os.utime(disk, (now[0] - 1801, now[0] - 1801))
    base = store.read(NFD)[2]
    digest = store.write(NFC, {}, "compiled", base)
    assert store.is_tracked_version(NFD, digest)
    os.utime(disk, (now[0], now[0]))
    assert store.scan(now[0]) == []
    now[0] += 1801
    assert store.scan(now[0]) == []
    assert rows(database, "SELECT path FROM wiki_page") == [(NFC,)]
    assert len(list(store.root.rglob("*.md"))) == 1
    assert store._git("ls-tree", "-rz", "--name-only", "HEAD") == NFC + "\0"

    disk.write_text("actual human change")
    os.utime(disk, (now[0], now[0]))
    assert store.scan(now[0]) == []
    now[0] += 1801
    edits = store.scan(now[0])
    assert len(edits) == 1
    assert edits[0].path == NFC
    assert "+actual human change" in edits[0].diff
    store.acknowledge(edits[0])
    assert store.scan(now[0] + 1801) == []


def test_nfd_write_uses_nfc_keys(database, tmp_path: Path) -> None:
    store = WikiStore(database, tmp_path / "vault", tmp_path / "state")
    digest = store.write(NFD, {}, "compiled", None)
    assert store.is_tracked_version(NFC, digest)
    assert rows(database, "SELECT path FROM wiki_page") == [(NFC,)]


def test_head_equal_repairs_baseline_without_commit(database, tmp_path: Path) -> None:
    store = WikiStore(database, tmp_path / "vault", tmp_path / "state")
    store.write("page.md", {}, "compiled\n\n", None)
    target = store.root / "page.md"
    data = target.read_bytes()
    head = store._git("rev-parse", "HEAD")
    run(database, "UPDATE wiki_page SET content=%s", (b"stale baseline",))
    os.utime(target, (10000, 10000))
    assert store.scan(10000) == []
    assert store.scan(11801) == []
    assert store._git("rev-parse", "HEAD") == head
    assert rows(
        database, "SELECT content, rev, mtime, candidate, since FROM wiki_page"
    ) == [(data, head, 10000, None, None)]
    assert rows(database, "SELECT count(*) FROM wiki_pending_edit") == [(0,)]


@pytest.mark.parametrize("canonical_exists", [False, True])
def test_migrate_paths_idempotently(
    database, tmp_path: Path, canonical_exists: bool
) -> None:
    vault, state = tmp_path / "vault", tmp_path / "state"
    store = WikiStore(database, vault, state)
    store.write(NFC, {}, "compiled", None)
    columns = "path, content, rev, readonly, candidate, since, mtime"
    [original] = rows(database, f"SELECT {columns} FROM wiki_page")
    run(
        database,
        f"INSERT INTO wiki_page ({columns}) VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (NFD, b"old", "legacy", False, "candidate", 1, 2),
    )
    if not canonical_exists:
        run(database, "DELETE FROM wiki_page WHERE path=%s", (NFC,))
    run(
        database,
        "INSERT INTO wiki_pending_edit (rev, payload) VALUES (%s, %s)",
        ("pending", json.dumps({"path": NFD})),
    )
    for _ in range(2):
        store = WikiStore(database, vault, state)
        pages = rows(database, f"SELECT {columns} FROM wiki_page")
        assert len(pages) == 1
        assert pages[0][0] == NFC
        assert pages[0][1:] == (
            original[1:]
            if canonical_exists
            else (b"old", "legacy", False, "candidate", 1, 2)
        )
        [(payload,)] = rows(database, "SELECT payload FROM wiki_pending_edit")
        assert json.loads(payload)["path"] == NFC


def test_existing_decomposed_wiki_root_and_symlink_guard(
    database, tmp_path: Path
) -> None:
    vault = tmp_path / "vault"
    root = vault / unicodedata.normalize("NFD", "위키")
    root.mkdir(parents=True)
    store = WikiStore(database, vault, tmp_path / "state", wiki_root="위키")
    assert store.root.samefile(root)
    assert len(list(vault.iterdir())) == 1
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / unicodedata.normalize("NFD", "연결")).symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        store.write("연결/escape.md", {}, "must not write", None)
    assert list(outside.iterdir()) == []


def test_nfd_path_and_text_without_real_edit_produces_no_thread(
    database, tmp_path: Path
) -> None:
    """11/12 regression: decomposition alone must never publish a human edit."""
    store = WikiStore(database, tmp_path / "vault", tmp_path / "state")
    store.write(NFC, {}, "한글 본문", None)
    original = store.root / NFC
    data = original.read_text()
    decomposed = store.root / NFD
    if original != decomposed:
        decomposed.parent.mkdir(parents=True, exist_ok=True)
        original.rename(decomposed)
    decomposed.write_text(unicodedata.normalize("NFD", data))
    os.utime(decomposed, (10000, 10000))
    assert store.scan(10000) == []
    assert store.scan(11801) == []
    assert rows(database, "SELECT count(*) FROM wiki_pending_edit") == [(0,)]
