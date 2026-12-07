"""Tests for optional git commits in temporary repositories."""

from __future__ import annotations

import datetime
import shutil
import subprocess
from pathlib import Path

import pytest

from md_memory.commits import Committer
from md_memory.index import Index
from md_memory.vault import Vault
from md_memory.writer import Writer

GIT_EXE = shutil.which("git")


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        [GIT_EXE or "git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout


@pytest.mark.skipif(GIT_EXE is None, reason="git executable is not available")
def test_writer_commits_only_written_file_with_client_author(tmp_path: Path) -> None:
    repo = tmp_path / "vault"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")

    (repo / "existing.md").write_text("---\ntype: note\n---\n# Existing\n", encoding="utf-8")
    _git(repo, "add", "existing.md")
    _git(repo, "commit", "-m", "Initial commit")

    # Unrelated dirty file must not be included in agent commits.
    (repo / "untracked.md").write_text("# Untracked\n", encoding="utf-8")
    (repo / "existing.md").write_text("---\ntype: note\n---\n# Edited locally\n", encoding="utf-8")

    vault = Vault(repo)
    idx = Index(vault)
    idx.refresh()
    committer = Committer(repo, enabled=True)
    writer = Writer(
        vault,
        idx,
        client="claude-code",
        client_is_remote=True,
        committer=committer,
        today=lambda: datetime.date(2026, 5, 1),
    )

    res = writer.create("notes/agent-note.md", body="Created by agent", type="note")
    assert committer.enabled is True
    assert res.commit is not None
    assert res.warning is None

    author = _git(repo, "log", "-1", "--format=%an").strip()
    assert author == "claude-code"

    changed_files = _git(repo, "show", "--name-only", "--format=", res.commit).strip().splitlines()
    assert changed_files == ["notes/agent-note.md"]

    status = _git(repo, "status", "--porcelain")
    assert "existing.md" in status
    assert "untracked.md" in status


@pytest.mark.skipif(GIT_EXE is None, reason="git executable is not available")
def test_committer_refuses_parent_repo_when_vault_is_subdirectory(tmp_path: Path) -> None:
    outer = tmp_path / "outer"
    outer.mkdir()
    _git(outer, "init")
    _git(outer, "config", "user.name", "Outer")
    _git(outer, "config", "user.email", "outer@example.com")
    (outer / "root.txt").write_text("root\n", encoding="utf-8")
    _git(outer, "add", "root.txt")
    _git(outer, "commit", "-m", "Outer")

    sub_vault = outer / "subvault"
    sub_vault.mkdir()
    committer = Committer(sub_vault, enabled=True)
    assert committer.enabled is False
    assert committer.commit("note.md", "claude-code", "Should not commit") is None
