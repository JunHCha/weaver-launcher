"""Reference lookup returns the chunks the SQLite FTS5 trigram index returned.

A person's query finds chunks whose heading, text, tags or folder contain one
of its words of three or more characters, ignoring case, in FTS5's bm25 order
and within the requested limit. Tag lookups come first. Shorter words and
query syntax never match by themselves, secrets never reach the index, and a
sync indexes only the files it may read.

The expected results come from an in-memory SQLite FTS5 trigram table built
from the same chunks and queried the former way, so every case compares the
PostgreSQL search with the implementation it replaced.
"""

import re
import sqlite3
import unicodedata
from contextlib import closing
from pathlib import Path

import pytest
from server.tests.reference.conftest import ConfigFactory, Origin, company_toml, git

from weaver.context import ContextDictionary
from weaver.reference import ReferenceIndex, find_references, sync_all

ROUTER = (
    "---\ntags: [infra/network/router]\n---\n# Router\n라우터 펌웨어 업데이트 절차\n"
).encode()


def _home_mapper(tags, folder):  # type: ignore[no-untyped-def]
    return (f"개인/{folder}" if folder else "개인",)


def index_vault(database, root: Path, files: dict[str, str]) -> ReferenceIndex:  # type: ignore[no-untyped-def]
    for name, body in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)
    index = ReferenceIndex(database)
    index.index_files(
        "개인", root, None, commit=None, wiki_folder=None, mapper=_home_mapper
    )
    return index


def former_search(database, query: str, limit: int) -> list[tuple[str, int, float]]:  # type: ignore[no-untyped-def]
    """The removed implementation: FTS5 trigram MATCH ranked by bm25."""
    tokens = [
        t
        for t in re.findall(r"\w+", unicodedata.normalize("NFC", query))
        if len(t) >= 3
    ]
    match = " OR ".join(f'"{t}"' for t in tokens)
    if not match:
        return []
    with database.connection() as conn:
        rows = conn.execute(
            "SELECT path, ordinal, heading, text, tags, folder FROM reference_chunk"
            " ORDER BY id"
        ).fetchall()
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(
            "CREATE VIRTUAL TABLE f USING fts5(heading, text, tags, folder,"
            " path UNINDEXED, ordinal UNINDEXED, tokenize='trigram')"
        )
        db.executemany(
            "INSERT INTO f VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    r["heading"],
                    r["text"],
                    " ".join(r["tags"]),
                    r["folder"],
                    r["path"],
                    r["ordinal"],
                )
                for r in rows
            ],
        )
        found = db.execute(
            "SELECT path, ordinal, bm25(f) AS rank FROM f WHERE f MATCH ?"
            " ORDER BY rank, path, ordinal LIMIT ?",
            (match, limit),
        ).fetchall()
    return [(path, int(ordinal), -float(rank)) for path, ordinal, rank in found]


CORPUS = {
    "notes/router.md": "# 라우터\n라우터펌웨어업데이트 절차와 펌웨어 백업\n",
    "notes/switch.md": "# Switch\nCore ROUTER uplink, router config 펌웨어\n",
    "notes/backup.md": "# 백업\n설정 백업 일정 snake_case_name 100% 완료\n",
    "notes/long.md": "# 긴 문서\n" + "펌웨어 " * 30 + "\n\n## 둘째\n펌웨어 관련 메모\n",
    "notes/english.md": "# Release\nFirmware release notes for Router v2\n",
    "projects/gamma.md": "# Gamma\n감마 프로젝트 회의록, router 교체\n",
    "projects/aaaa.md": "# Aaaa\naaaaa aaaa\n",
}


@pytest.mark.parametrize(
    "query",
    [
        pytest.param("펌웨어", id="korean_word"),
        pytest.param("웨어업", id="korean_substring_inside_a_word"),
        pytest.param("라우터 펌웨어", id="two_words_ranked"),
        pytest.param("ROUTER", id="upper_case"),
        pytest.param("rOuTeR config", id="mixed_case"),
        pytest.param("snake_case", id="underscore_is_literal"),
        pytest.param("100%", id="percent_is_literal"),
        pytest.param("aaaa", id="overlapping_occurrences"),
        pytest.param('라우터" OR *', id="quote_and_operator"),
        pytest.param("NEAR( 펌웨어", id="near_syntax"),
        pytest.param("펌웨어 펌웨어", id="repeated_word"),
        pytest.param("notes", id="folder_column"),
        pytest.param("개인/projects", id="tag_column"),
        pytest.param("없는단어", id="no_match"),
    ],
)
def test_search_matches_the_former_trigram_index(database, tmp_path, query) -> None:  # type: ignore[no-untyped-def]
    index_vault(database, tmp_path / "vault", CORPUS)
    expected = former_search(database, query, 20)
    hits = find_references(database, [], query, 20)
    assert [(h.path, h.ordinal) for h in hits] == [(p, o) for p, o, _ in expected]
    assert [h.score for h in hits] == pytest.approx([s for _, _, s in expected])
    assert all(h.match == "fts" for h in hits)


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_limit_keeps_the_best_ranked_chunks(database, tmp_path, limit) -> None:  # type: ignore[no-untyped-def]
    index_vault(database, tmp_path / "vault", CORPUS)
    expected = former_search(database, "펌웨어 router", limit)
    hits = find_references(database, [], "펌웨어 router", limit)
    assert len(hits) == limit
    assert [(h.path, h.ordinal) for h in hits] == [(p, o) for p, o, _ in expected]


@pytest.mark.parametrize("query", ["ab", "펌웨", "a b c", "", "  "])
def test_words_shorter_than_three_characters_match_nothing(  # type: ignore[no-untyped-def]
    database, tmp_path, query
) -> None:
    index_vault(database, tmp_path / "vault", CORPUS)
    assert former_search(database, query, 20) == []
    assert find_references(database, [], query, 20) == []


def test_find_references_tag_first_then_fts(
    database, origin: Origin, make_config: ConfigFactory
) -> None:
    origin.commit(
        {
            "infra/network/router.md": ROUTER,
            "wiki/other.md": "# 다른 문서\n라우터 펌웨어 이야기\n".encode(),
            "wiki/third.md": "# 셋째\n펌웨어 목록\n".encode(),
        }
    )
    config, _ = make_config(company_toml(origin))
    sync_all(config, database)
    hits = find_references(database, ["회사/infra/network"], "라우터 펌웨어", 3)
    assert 1 < len(hits) <= 3
    assert hits[0].match == "tag" and hits[0].path == "infra/network/router.md"
    assert all(h.match == "fts" for h in hits[1:])
    assert len({(h.sphere, h.path, h.ordinal) for h in hits}) == len(hits)
    short = find_references(database, ["회사/infra/network"], "ab")
    assert [h.match for h in short] == ["tag"]
    with pytest.raises(ValueError):
        find_references(database, [], "x", 0)
    with pytest.raises(ValueError):
        find_references(database, [], "x", 21)


def test_find_before_any_sync_is_empty(database) -> None:  # type: ignore[no-untyped-def]
    assert find_references(database, ["a"], "query") == []


def _stored_text(database) -> str:  # type: ignore[no-untyped-def]
    parts: list[str] = []
    with database.connection() as conn:
        for table in ("reference_file", "reference_chunk", "reference_vault_state"):
            for row in conn.execute(f"SELECT * FROM {table}").fetchall():
                parts.extend(str(v) for v in row.values())
    return "\n".join(parts)


def test_secrets_never_reach_index(
    database, origin: Origin, make_config: ConfigFactory
) -> None:
    origin.commit(
        {
            "keys/server.pem": b"-----BEGIN CERTIFICATE-----\nabc\n",
            "a.md": b"---\ntitle: sk-abcdefghijklmnopqrstuvwx\n---\n# A\napi_key = sk-abcdefghijklmnopqrstuvwx\n",
        }
    )
    config, _ = make_config(company_toml(origin))
    sync_all(config, database)
    assert "sk-abc" not in _stored_text(database)
    assert ReferenceIndex(database).known_paths("회사") == {"a.md"}


def test_home_vault_excludes_weaver_and_dotdirs(
    database, make_config: ConfigFactory
) -> None:
    config, _ = make_config(
        '[reference]\ndefault_sphere = "개인"\n[[reference.vault]]\nsphere = "개인"\nsource = "home"\n'
        'include = ["3. Resource"]\n'
    )
    root = config.vault_root
    for name in (
        "Weaver/x.md",
        ".obsidian/a.md",
        ".trash/b.md",
        "3. Resource/golf/swing.md",
        "other/y.md",
    ):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("# T\nbody text\n")
    [first] = sync_all(config, database)
    index = ReferenceIndex(database)
    assert index.known_paths("개인") == {"3. Resource/golf/swing.md"}
    assert first.indexed == 1
    [second] = sync_all(config, database)
    assert second.indexed == 0 and not second.full
    (root / "3. Resource/golf/swing.md").unlink()
    [third] = sync_all(config, database)
    assert third.removed == 1
    assert index.known_paths("개인") == set()


SECRET_TAG = "Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MEFCQ0RFRkdISUpLTE1OT1BRUlNUVVZXWFla"


def test_secret_tags_and_links_never_reach_index(
    database, origin: Origin, make_config: ConfigFactory
) -> None:
    origin.commit(
        {
            "a.md": (
                f"---\ntags: [{SECRET_TAG}]\n---\n# A\n"
                "링크 [[sk-abcdefghijklmnopqrstuvwx]] 본문 #" + SECRET_TAG + "\n"
            ).encode()
        }
    )
    config, _ = make_config(company_toml(origin))
    sync_all(config, database)
    text = _stored_text(database)
    assert "sk-abcdefghijklmnopqrstuvwx" not in text
    assert SECRET_TAG not in text
    for needle in ("abcdefghijk", "Zm9vYmFyYm"):
        assert find_references(database, [], needle) == []


def test_rename_leaves_only_new_path(
    database, origin: Origin, make_config: ConfigFactory
) -> None:
    origin.commit({"old.md": "# T\n이전 이름 본문\n".encode()})
    config, _ = make_config(company_toml(origin))
    sync_all(config, database)
    git(origin.path, "mv", "old.md", "new.md")
    git(origin.path, "commit", "-m", "mv")
    [report] = sync_all(config, database)
    assert not report.full
    assert ReferenceIndex(database).known_paths("회사") == {"new.md"}


def test_home_sync_maps_para_and_leaves_archive_untagged(
    database, make_config: ConfigFactory
) -> None:
    config, _ = make_config(
        '[reference]\ndefault_sphere = "개인"\n[[reference.vault]]\nsphere = "개인"\nsource = "home"\n'
    )
    for name, body in {
        "3. Resource/golf/swing.md": "# Swing\n임팩트 연습 메모\n",
        "4. Archive/old.md": "# Old\n보관된 옛날 메모\n",
    }.items():
        target = config.vault_root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)
    sync_all(config, database)
    assert ReferenceIndex(database).tree_tags("개인") == {"개인/golf"}
    names = {
        e.name
        for e in ContextDictionary(config.state_root, archive=None).list_entries()
    }
    assert {"개인", "개인/golf", "개인/미분류"} <= names
    assert not any("Archive" in n or "old" in n for n in names)
    assert find_references(database, [], "보관된 옛날")


def test_home_include_paths_are_relative_to_the_include_prefix(
    database, make_config: ConfigFactory
) -> None:
    config, _ = make_config(
        '[reference]\ndefault_sphere = "가족"\n[[reference.vault]]\nsphere = "가족"\nsource = "home"\n'
        'include = ["2. Area/가족"]\n'
    )
    root = config.vault_root
    for name in ("2. Area/가족/행사/x.md", "2. Area/가족/top.md"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("# T\nbody text\n")
    sync_all(config, database)

    def tags() -> dict[str, list[str]]:
        hits = find_references(database, ["가족"], "", 20)
        return {h.path: list(h.tags) for h in hits}

    assert tags() == {
        "2. Area/가족/행사/x.md": ["가족/행사"],
        "2. Area/가족/top.md": ["가족"],
    }
    # incremental sync keeps the same mapping
    (root / "2. Area/가족/행사/y.md").write_text("# Y\nmore text\n")
    sync_all(config, database)
    assert tags()["2. Area/가족/행사/y.md"] == ["가족/행사"]


COMMON = {
    f"common/{n}.md": f"# 문서 {n}\n공통단어 {'공통단어 ' * n}기타 {n}번 내용\n"
    for n in range(5)
} | {"common/rare.md": "# 드문 문서\n드문단어 하나\n"}


def test_word_in_most_chunks_ranks_with_the_idf_floor(database, tmp_path) -> None:  # type: ignore[no-untyped-def]
    index_vault(database, tmp_path / "vault", COMMON)
    for query in ("공통단어", "공통단어 드문단어"):
        expected = former_search(database, query, 20)
        hits = find_references(database, [], query, 20)
        assert [(h.path, h.ordinal) for h in hits] == [(p, o) for p, o, _ in expected]
        assert [h.score for h in hits] == pytest.approx([s for _, _, s in expected])


def test_query_with_many_words_matches_the_former_index(database, tmp_path) -> None:  # type: ignore[no-untyped-def]
    index_vault(database, tmp_path / "vault", CORPUS)
    query = (
        "라우터 펌웨어 업데이트 절차 백업 설정 일정 Router Firmware release 감마 회의록"
    )
    expected = former_search(database, query, 20)
    hits = find_references(database, [], query, 20)
    assert [(h.path, h.ordinal) for h in hits] == [(p, o) for p, o, _ in expected]
    assert [h.score for h in hits] == pytest.approx([s for _, _, s in expected])


def test_query_beyond_the_bounds_keeps_first_words_and_word_prefixes(
    database, tmp_path
) -> None:  # type: ignore[no-untyped-def]
    from weaver.reference.index import MAX_QUERY_WORDS, MAX_WORD_CHARS

    long_word = "펌웨어" + "가" * 70
    index_vault(
        database,
        tmp_path / "vault",
        CORPUS | {"notes/long-word.md": f"# 긴 단어\n{long_word[:MAX_WORD_CHARS]}끝\n"},
    )
    fillers = [f"없는단어{n:02d}" for n in range(MAX_QUERY_WORDS)]
    too_many = " ".join([*fillers, "펌웨어"])  # the 17th word is dropped
    assert find_references(database, [], too_many, 20) == []
    assert former_search(database, " ".join(fillers), 20) == []
    expected = former_search(database, long_word[:MAX_WORD_CHARS], 20)
    hits = find_references(database, [], long_word, 20)
    assert expected and [(h.path, h.ordinal) for h in hits] == [
        (p, o) for p, o, _ in expected
    ]


def test_ranking_without_stored_totals_is_the_same(database, tmp_path) -> None:  # type: ignore[no-untyped-def]
    index_vault(database, tmp_path / "vault", CORPUS)
    stored = find_references(database, [], "펌웨어 router", 20)
    with database.connection() as conn:
        conn.execute("DELETE FROM reference_stats")
    assert find_references(database, [], "펌웨어 router", 20) == stored


def test_stored_totals_follow_every_sync_change(database, tmp_path) -> None:  # type: ignore[no-untyped-def]
    def totals() -> tuple[object, object]:
        with database.connection() as conn:
            stored = conn.execute(
                "SELECT chunks, tokens FROM reference_stats"
            ).fetchone()
            live = conn.execute(
                "SELECT count(*) AS chunks, COALESCE(sum(token_count), 0) AS tokens"
                " FROM reference_chunk"
            ).fetchone()
        return stored, live

    index = index_vault(database, tmp_path / "vault", CORPUS)
    stored, live = totals()
    assert stored == live and live["chunks"] > 0
    index.remove("개인", ["notes/router.md", "notes/long.md"])
    stored, live = totals()
    assert stored == live
