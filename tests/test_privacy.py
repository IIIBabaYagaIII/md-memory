"""Tests for privacy filtering and indistinguishability between missing and hidden notes."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from md_memory.index import Index, NoteNotFound
from md_memory.vault import Vault


def test_remote_cannot_read_private_note_and_error_matches_missing(index: Index) -> None:
    with pytest.raises(NoteNotFound) as missing_exc:
        index.read("personal/does-not-exist.md", client_is_remote=True)

    with pytest.raises(NoteNotFound) as hidden_exc:
        index.read("personal/salary-notes.md", client_is_remote=True)

    # Error message must not leak path existence, 'private', or 'hidden'.
    assert "salary-notes" in str(hidden_exc.value)
    assert "does-not-exist" in str(missing_exc.value)
    assert "private" not in str(hidden_exc.value).lower()
    assert "hidden" not in str(hidden_exc.value).lower()
    assert str(missing_exc.value).replace("does-not-exist", "x") == str(hidden_exc.value).replace(
        "salary-notes", "x"
    )

    # Local client reads the private note normally.
    local_note = index.read("personal/salary-notes.md", client_is_remote=False)
    assert local_note.fields["privacy"] == "private"
    assert "Compensation" in local_note.body


def test_find_search_and_vault_info_hide_private_notes_from_remote(index: Index) -> None:
    remote_notes, remote_total = index.find(client_is_remote=True)
    local_notes, local_total = index.find(client_is_remote=False)

    assert remote_total == 5
    assert local_total == 7
    assert all(n.privacy == "public" for n in remote_notes)
    assert "personal/salary-notes.md" not in {n.path for n in remote_notes}

    remote_hits, remote_search_total = index.search("compensation", client_is_remote=True)
    local_hits, local_search_total = index.search("compensation", client_is_remote=False)
    assert remote_search_total == 0
    assert remote_hits == []
    assert local_search_total == 1
    assert local_hits[0].note.path == "personal/salary-notes.md"

    remote_info = index.vault_info(client="claude-code", client_is_remote=True, commits_enabled=False)
    local_info = index.vault_info(client="local-agent", client_is_remote=False, commits_enabled=False)
    assert remote_info.notes == 5
    assert local_info.notes == 7
    assert "finance" not in remote_info.tags
    assert "finance" in local_info.tags


def test_broken_frontmatter_fails_closed_as_private(vault_dir: Path) -> None:
    (vault_dir / "broken.md").write_text(
        "---\nprivacy: private\nprivacy: public\n---\nSensitive fallback body\n",
        encoding="utf-8",
    )
    idx = Index(Vault(vault_dir))
    idx.refresh()

    with pytest.raises(NoteNotFound):
        idx.read("broken.md", client_is_remote=True)

    local_content = idx.read("broken.md", client_is_remote=False)
    assert "Sensitive fallback body" in local_content.body

    remote_info = idx.vault_info(client="claude-code", client_is_remote=True, commits_enabled=False)
    local_info = idx.vault_info(client="local-agent", client_is_remote=False, commits_enabled=False)
    assert all(p.path != "broken.md" for p in remote_info.problems)
    assert any(p.path == "broken.md" for p in local_info.problems)


def test_symlinks_are_ignored_by_vault_and_index(tmp_path: Path) -> None:
    vault_root = tmp_path / "vault"
    vault_root.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("---\nprivacy: public\n---\nOutside secret\n", encoding="utf-8")
    link = vault_root / "escaped.md"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks require elevated privileges on this host")

    idx = Index(Vault(vault_root))
    idx.refresh()
    assert idx.count() == 0
    with pytest.raises(NoteNotFound):
        idx.read("escaped", client_is_remote=False)
