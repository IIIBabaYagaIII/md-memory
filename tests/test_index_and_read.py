"""Tests for indexing, read, find, search, and vault_info."""

from __future__ import annotations

from pathlib import Path

import pytest

from md_memory.index import AmbiguousNote, Index, NoteNotFound, SearchError
from md_memory.vault import PathEscapeError, Vault


def test_read_by_path_and_bare_name_returns_version_and_fields(index: Index) -> None:
    by_path = index.read("architecture/cache-layer.md", client_is_remote=True)
    by_name = index.read("cache-layer", client_is_remote=True)

    assert by_path == by_name
    assert by_path.path == "architecture/cache-layer.md"
    assert by_path.name == "cache-layer"
    assert len(by_path.version) == 64
    assert by_path.fields["type"] == "decision"
    assert by_path.fields["tags"] == ["backend", "caching", "redis"]
    assert "# Cache Layer Decision" in by_path.body


def test_read_note_without_frontmatter(index: Index) -> None:
    content = index.read("notes/no-frontmatter.md", client_is_remote=True)
    assert content.fields == {}
    assert "# Plain Markdown Note" in content.body


def test_find_filters_by_type_status_tag_folder_and_custom_field(
    vault_dir: Path, index: Index
) -> None:
    (vault_dir / "architecture/cache-layer.md").write_text(
        (vault_dir / "architecture/cache-layer.md")
        .read_text(encoding="utf-8")
        .replace("status: active", "status: active\nowner: platform"),
        encoding="utf-8",
    )

    decisions, total_dec = index.find(type="decision", client_is_remote=False)
    assert total_dec == 1
    assert decisions[0].path == "architecture/cache-layer.md"

    backend_notes, total_backend = index.find(tag="BACKEND", client_is_remote=True)
    assert total_backend == 2
    assert {n.path for n in backend_notes} == {
        "architecture/cache-layer.md",
        "meetings/2026-03-10-api-sync.md",
    }

    guides, total_guides = index.find(folder="guides", client_is_remote=True)
    assert total_guides == 1
    assert guides[0].path == "guides/release-checklist.md"

    owned, total_owned = index.find(field="owner", value="platform", client_is_remote=True)
    assert total_owned == 1
    assert owned[0].path == "architecture/cache-layer.md"


def test_search_fts5_ranks_and_supports_prefix_and_punctuation(index: Index) -> None:
    hits, total = index.search("cursor!", client_is_remote=True)
    assert total == 1
    assert hits[0].note.path == "meetings/2026-03-10-api-sync.md"
    assert "cursor" in hits[0].snippet.lower()

    # Special FTS5 syntax characters are quoted safely as plain text.
    hits_or, _ = index.search("Redis OR", client_is_remote=True)
    assert hits_or == []


def test_search_rejects_empty_and_oversized_queries(index: Index) -> None:
    with pytest.raises(SearchError):
        index.search("   ", client_is_remote=True)
    with pytest.raises(SearchError):
        index.search("word " * 31, client_is_remote=True)
    with pytest.raises(SearchError):
        index.search("a" * 501, client_is_remote=True)


def test_unchanged_vault_skips_rebuild_and_detects_edits(
    vault_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v = Vault(vault_dir)
    idx = Index(v)
    assert idx.refresh() is True

    rebuilds: list[int] = []
    original = Index.rebuild
    monkeypatch.setattr(
        Index, "rebuild", lambda self, *a, **kw: rebuilds.append(1) or original(self, *a, **kw)
    )
    assert idx.refresh() is False
    assert rebuilds == []

    (vault_dir / "notes/fresh.md").write_text("---\ntype: note\n---\nNew note\n", encoding="utf-8")
    assert idx.refresh() is True
    assert rebuilds == [1]


def test_resolve_ambiguous_visible_notes_raises(index: Index) -> None:
    # Local client sees both notes/summary.md and personal/summary.md.
    with pytest.raises(AmbiguousNote, match="notes/summary.md"):
        index.resolve("summary", client_is_remote=False)

    # Remote client sees only notes/summary.md, so bare 'summary' resolves unambiguously.
    resolved = index.resolve("summary", client_is_remote=True)
    assert resolved.path == "notes/summary.md"


def test_read_rejects_path_traversal(index: Index) -> None:
    with pytest.raises(PathEscapeError):
        index.read("../secret.md", client_is_remote=False)
    with pytest.raises(PathEscapeError):
        index.read("/etc/passwd", client_is_remote=False)
    with pytest.raises(NoteNotFound):
        index.read("does-not-exist.md", client_is_remote=False)
