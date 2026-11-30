import json
import os
import subprocess
from dataclasses import asdict
from pathlib import Path

import pytest
from server.tests.wiki.sql import rows, run

from weaver.wiki.store import HASH_KEY, HumanEdit, HumanEditPending, WikiStore


def test_write_guards_and_race(
    database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [10000.0]
    store = WikiStore(
        database, tmp_path / "vault", tmp_path / "state", clock=lambda: now[0]
    )
    rev = store.write("page.md", {"title": "hello"}, "one", None)
    path = store.root / "page.md"
    assert f"{HASH_KEY}:" in path.read_text()
    with pytest.raises(HumanEditPending):
        store.write("page.md", {}, "two", "wrong")
    with pytest.raises(HumanEditPending):
        store.write("page.md", {}, "two", rev)
    os.utime(path, (now[0], now[0]))
    now[0] += 1801
    monkeypatch.setattr(store, "_before_replace", lambda: path.write_text("human edit"))
    with pytest.raises(HumanEditPending):
        store.write("page.md", {}, "two", rev)
    assert path.read_text() == "human edit"


def test_human_stability_delivery_and_authors(database, tmp_path: Path) -> None:
    now = [10000.0]
    store = WikiStore(
        database, tmp_path / "vault", tmp_path / "state", clock=lambda: now[0]
    )
    store.write("page.md", {"title": "old"}, "original", None)
    path = store.root / "page.md"
    os.utime(path, (now[0], now[0]))
    now[0] += 1801
    os.utime(path, (now[0], now[0]))
    assert store.scan(now[0]) == []
    path.write_text('---\ntitle: "new"\n---\nfirst')
    os.utime(path, (now[0], now[0]))
    assert store.scan(now[0]) == []
    now[0] += 1000
    path.write_text('---\ntitle: "new"\n---\nfinal')
    os.utime(path, (now[0], now[0]))
    assert store.scan(now[0]) == []
    now[0] += 1801
    edits = store.scan(now[0])
    assert len(edits) == 1
    assert "original" in edits[0].diff and "final" in edits[0].diff
    assert "first" not in edits[0].diff
    assert edits[0].frontmatter_before["title"] == "old"
    assert edits[0].frontmatter_after["title"] == "new"
    reopened = WikiStore(
        database, tmp_path / "vault", tmp_path / "state", clock=lambda: now[0]
    )
    assert reopened.scan(now[0]) == edits
    reopened.acknowledge(edits[0])
    assert reopened.scan(now[0]) == []
    authors = (
        subprocess.check_output(
            ["git", "--git-dir", str(store.git_dir), "log", "--format=%an"]
        )
        .decode()
        .splitlines()
    )
    assert authors[:2] == ["human", "weaver"]
    assert not (store.root / ".git").exists()


def test_readonly_restore_and_paths(database, tmp_path: Path) -> None:
    store = WikiStore(database, tmp_path / "vault", tmp_path / "state")
    store.write("copy.md", {}, "original", None, readonly=True)
    path = store.root / "copy.md"
    path.write_text("changed")
    store.restore_readonly()
    assert "original" in path.read_text()
    assert store.scan(9999999999) == []
    with pytest.raises(ValueError):
        store.write("../outside", {}, "x", None)
    (store.root / "link").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        store.write("link/escape", {}, "x", None)


def test_new_human_page_and_ignored_paths(database, tmp_path: Path) -> None:
    now = 10000.0
    store = WikiStore(
        database, tmp_path / "vault", tmp_path / "state", clock=lambda: now
    )
    (store.root / "human.md").write_text("hello")
    os.utime(store.root / "human.md", (now, now))
    (store.root / ".hidden").write_text("ignored")
    (store.root / "ignored.tmp").write_text("ignored")
    (store.root / "link").symlink_to(tmp_path, target_is_directory=True)
    assert store.scan(now) == []
    edits = store.scan(now + 1801)
    assert len(edits) == 1 and edits[0].path == "human.md"
    assert "+hello" in edits[0].diff
    with pytest.raises(ValueError):
        WikiStore(
            database,
            tmp_path / "vault",
            tmp_path / "other",
            wiki_root="../escape",
        )


@pytest.mark.parametrize("suffix", [".png", ".apk", ".txt", ".json", ".csv", ".MD"])
def test_scan_silently_ignores_non_markdown(
    database, tmp_path: Path, caplog, suffix: str
) -> None:
    now = 10000.0
    store = WikiStore(
        database, tmp_path / "vault", tmp_path / "state", clock=lambda: now
    )
    folder = store.root / "attachments.md"
    folder.mkdir()
    path = folder / f"attachment{suffix}"
    data = b"\x89PNG\xff" if suffix in (".png", ".apk") else b'{"synthetic": true}'
    path.write_bytes(data)
    os.utime(path, (now, now))
    head = store._git("rev-parse", "HEAD")

    assert store.scan(now) == []
    assert store.scan(now + 1801) == []
    assert rows(database, "SELECT path FROM wiki_page") == []
    assert rows(database, "SELECT * FROM wiki_human_edit") == []
    assert store._git("rev-parse", "HEAD") == head
    assert path.read_bytes() == data
    assert caplog.records == []


@pytest.mark.parametrize("readonly", [False, True])
def test_startup_removes_legacy_non_markdown_rows_only(
    database, tmp_path: Path, readonly: bool
):
    store = WikiStore(database, tmp_path / "vault", tmp_path / "state")
    store.write("kept.md", {}, "synthetic markdown", None)
    (store.root / "kept.md").unlink()
    head = store._git("rev-parse", "HEAD")
    for name in (
        "image.png",
        "app.apk",
        "notes.txt",
        "data.json",
        "upper.MD",
        "missing.txt",
    ):
        if name != "missing.txt":
            (store.root / name).write_bytes(b"synthetic attachment")
        # Include a historical git entry to prove migration never removes it.
        head = store._commit(name, b"synthetic attachment", "human", "legacy file")
        run(
            database,
            "INSERT INTO wiki_page (path, content, rev, readonly, candidate, since,"
            " mtime) VALUES (%s, %s, %s, %s, 'candidate', 100, 100)",
            (name, b"", head, readonly),
        )
    columns = "path, content, rev, readonly, candidate, since, mtime"
    [markdown_row] = rows(
        database, f"SELECT {columns} FROM wiki_page WHERE path='kept.md'"
    )
    tree = store._git("ls-tree", "-r", "HEAD")

    for _ in range(2):
        store = WikiStore(database, tmp_path / "vault", tmp_path / "state")
        assert rows(database, f"SELECT {columns} FROM wiki_page") == [markdown_row]
        store.restore_readonly()
        assert store.scan(10000) == []
        assert store.scan(11801) == []
        assert store._git("rev-parse", "HEAD") == head
        assert store._git("ls-tree", "-r", "HEAD") == tree
        for name in ("image.png", "app.apk", "notes.txt", "data.json", "upper.MD"):
            assert (store.root / name).read_bytes() == b"synthetic attachment"
        assert not (store.root / "missing.txt").exists()
        assert not (store.root / "kept.md").exists()


def test_startup_preserves_only_markdown_edit_delivery_and_history(database, tmp_path):
    store = WikiStore(database, tmp_path / "vault", tmp_path / "state")
    edits = [
        HumanEdit(path, "base", path, "synthetic diff", {}, {})
        for path in ("kept.md", "notes.txt", "data.json", "upper.MD")
    ]
    for edit in edits:
        payload = json.dumps(asdict(edit))
        for table in ("wiki_pending_edit", "wiki_human_edit"):
            run(
                database,
                f"INSERT INTO {table} (rev, payload) VALUES (%s, %s)",
                (edit.new_rev, payload),
            )

    for _ in range(2):
        store = WikiStore(database, tmp_path / "vault", tmp_path / "state")
        assert store.scan(10000) == [edits[0]]
        assert [state.path for state in store.edit_states()] == ["kept.md"]
        assert rows(database, "SELECT rev FROM wiki_pending_edit") == [("kept.md",)]
        assert rows(database, "SELECT rev FROM wiki_human_edit") == [("kept.md",)]


def test_scan_detects_markdown_beside_ignored_files_and_in_subfolders(
    database, tmp_path
):
    store = WikiStore(database, tmp_path / "vault", tmp_path / "state")
    for directory in (store.root, store.root / "nested"):
        directory.mkdir(exist_ok=True)
        for name in ("page.md", "image.png", "notes.txt", "data.json", "upper.MD"):
            path = directory / name
            path.write_text("synthetic content")
            os.utime(path, (10000, 10000))

    assert store.scan(10000) == []
    edits = store.scan(11801)
    assert {edit.path for edit in edits} == {"page.md", "nested/page.md"}
    assert all("+synthetic content" in edit.diff for edit in edits)
    assert {row[0] for row in rows(database, "SELECT path FROM wiki_page")} == {
        "page.md",
        "nested/page.md",
    }


@pytest.mark.parametrize("digest", ["0b" + "a" * 62, "0e" + "1" * 62, "1" * 64])
def test_internal_hash_remains_text_even_when_it_looks_numeric(
    database, tmp_path, digest
):
    store = WikiStore(
        database, tmp_path / "vault", tmp_path / "state", settle_seconds=0
    )
    page = store.root / "hash.md"
    page.write_text(f"---\n{HASH_KEY}: {digest}\n---\n본문\n")
    props, body, _ = store.read("hash.md")
    assert props[HASH_KEY] == digest
    assert body == "본문\n"


def test_scan_records_nothing_when_the_human_commit_fails(
    database, tmp_path, monkeypatch
):
    now = [10000.0]
    store = WikiStore(
        database, tmp_path / "vault", tmp_path / "state", clock=lambda: now[0]
    )
    store.write("page.md", {}, "original", None)
    path = store.root / "page.md"
    path.write_text("human change")
    os.utime(path, (now[0], now[0]))
    assert store.scan(now[0]) == []
    now[0] += 1801
    real = store._commit

    def failing(path, data, author, message):
        if author == "human":
            raise subprocess.CalledProcessError(1, "git commit")
        return real(path, data, author, message)

    monkeypatch.setattr(store, "_commit", failing)
    with pytest.raises(subprocess.CalledProcessError):
        store.scan(now[0])
    [state] = store.edit_states()
    assert state.edit is None and state.path == "page.md"
    monkeypatch.setattr(store, "_commit", real)
    [edit] = store.scan(now[0])
    assert "+human change" in edit.diff


def test_human_edit_committed_before_a_failed_record_is_delivered_once(
    database, tmp_path, monkeypatch
):
    import psycopg

    now = [10000.0]
    store = WikiStore(
        database, tmp_path / "vault", tmp_path / "state", clock=lambda: now[0]
    )
    store.write("page.md", {}, "original", None)
    path = store.root / "page.md"
    path.write_text("human change")
    os.utime(path, (now[0], now[0]))
    assert store.scan(now[0]) == []
    now[0] += 1801
    real = store.pages.apply

    def lost(changes):  # the connection drops after git already has the edit
        raise psycopg.OperationalError("connection lost")

    monkeypatch.setattr(store.pages, "apply", lost)
    with pytest.raises(psycopg.OperationalError):
        store.scan(now[0])
    monkeypatch.setattr(store.pages, "apply", real)
    [edit] = store.scan(now[0])
    assert "+human change" in edit.diff
    assert edit.new_rev == store._git("log", "-1", "--format=%H", "--", "page.md")
    assert store.scan(now[0] + 1) == [edit]
    store.acknowledge(edit)
    restarted = WikiStore(
        database, tmp_path / "vault", tmp_path / "state", clock=lambda: now[0]
    )
    assert restarted.scan(now[0] + 1801) == []
    assert [s.edit for s in restarted.edit_states()] == [edit]
