"""macOS enumerates Korean filenames in decomposed Unicode form."""

import unicodedata

from server.tests.wiki.sql import rows, run

from weaver.wiki.store import WikiStore


def test_ai_page_is_not_rediscovered_as_human_when_walk_decomposes_name(
    database, tmp_path, monkeypatch
):
    store = WikiStore(
        database, tmp_path / "vault", tmp_path / "state", settle_seconds=0
    )
    path = "pages/계정 잠금.md"
    store.write(path, {}, "AI 기록", None)
    filename = unicodedata.normalize("NFD", "계정 잠금.md")
    monkeypatch.setattr(
        "weaver.wiki.store.os.walk",
        lambda *args, **kwargs: [(str(store.root / "pages"), [], [filename])],
    )
    assert store.scan(2_000_000_000) == []
    assert store.scan(2_000_000_001) == []
    assert rows(database, "SELECT path FROM wiki_page") == [(path,)]


def test_path_aliases_use_same_tracked_version_and_restore_readonly(database, tmp_path):
    store = WikiStore(
        database, tmp_path / "vault", tmp_path / "state", settle_seconds=0
    )
    path = "조회/열린 요청.md"
    alias = unicodedata.normalize("NFD", path)
    digest = store.write(alias, {}, "원문", None, readonly=True)
    assert store.is_tracked_version(path, digest)
    assert store.is_tracked_version(alias, digest)
    (store.root / path).write_text("편집")
    store.restore_readonly()
    assert store.read(path)[1] == "원문\n"


def test_migration_removes_empty_shadow_but_preserves_real_baseline(database, tmp_path):
    store = WikiStore(
        database, tmp_path / "vault", tmp_path / "state", settle_seconds=0
    )
    path = "pages/계정 잠금.md"
    digest = store.write(path, {}, "기록", None)
    run(
        database,
        "INSERT INTO wiki_page (path, content, rev, readonly, candidate, since)"
        " VALUES (%s, %s, %s, false, 'shadow', 100)",
        (unicodedata.normalize("NFD", path), b"", "old"),
    )
    restarted = WikiStore(
        database, tmp_path / "vault", tmp_path / "state", settle_seconds=0
    )
    assert restarted.is_tracked_version(path, digest)
    assert restarted.scan(2000) == []
    assert rows(database, "SELECT count(*) FROM wiki_page") == [(1,)]
