"""Tests for atomic writes, version conflict detection, log sections, and path guards."""

from __future__ import annotations

import datetime
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from md_memory.config import SchemaConfig
from md_memory.index import Index, NoteNotFound
from md_memory.vault import PathEscapeError, Vault
from md_memory.writer import VersionConflictError, WriteError, Writer


def _make_writer(
    vault_dir: Path,
    *,
    client: str = "local-agent",
    client_is_remote: bool = False,
) -> tuple[Index, Writer]:
    v = Vault(vault_dir)
    schema = SchemaConfig(
        types=("note", "guide", "decision", "meeting", "reference"),
        statuses=("draft", "active", "done", "archived"),
    )
    idx = Index(v, schema=schema)
    idx.refresh()
    writer = Writer(
        v,
        idx,
        client=client,
        client_is_remote=client_is_remote,
        schema=schema,
        today=lambda: datetime.date(2026, 4, 15),
    )
    return idx, writer


def test_create_and_read_roundtrip(vault_dir: Path) -> None:
    idx, writer = _make_writer(vault_dir, client="claude-code", client_is_remote=True)
    res = writer.create(
        "guides/deploy",
        body="Run database migrations before starting the new workers.",
        title="Deployment Guide",
        type="guide",
        status="draft",
        tags=["ops", "deploy"],
    )

    assert res.path == "guides/deploy.md"
    assert len(res.version) == 64

    content = idx.read("guides/deploy.md", client_is_remote=True)
    assert content.version == res.version
    assert content.fields["created"] == "2026-04-15"
    assert content.fields["updated"] == "2026-04-15"
    assert content.fields["privacy"] == "public"
    assert "# Deployment Guide" in content.body
    assert "migrations" in content.body


def test_create_blocks_duplicate_remote_private_and_path_escape(vault_dir: Path) -> None:
    _, remote_writer = _make_writer(vault_dir, client="claude-code", client_is_remote=True)

    with pytest.raises(WriteError, match="already exists"):
        remote_writer.create("guides/release-checklist.md", body="Overwrite attempt")

    with pytest.raises(WriteError, match="private"):
        remote_writer.create("personal/secret.md", body="Secret", privacy_value="private")

    with pytest.raises(PathEscapeError):
        remote_writer.create("../outside.md", body="Escape")

    with pytest.raises(PathEscapeError):
        remote_writer.create(".obsidian/plugin.md", body="Hidden dir")


def test_update_version_conflict_and_concurrent_race(vault_dir: Path) -> None:
    idx, writer = _make_writer(vault_dir)
    initial = idx.read("guides/release-checklist.md", client_is_remote=False)

    updated = writer.update(
        "guides/release-checklist.md",
        version=initial.version,
        append="4. Announce release in team channel.",
    )
    assert updated.version != initial.version

    # Stale version must fail without modifying the file.
    with pytest.raises(VersionConflictError, match="Version conflict"):
        writer.update(
            "guides/release-checklist.md",
            version=initial.version,
            body="Stale overwrite",
        )

    # Concurrent threads racing with the same version: exactly one wins.
    current = idx.read("guides/release-checklist.md", client_is_remote=False)

    def attempt(tag: str) -> str:
        try:
            writer.update(
                "guides/release-checklist.md",
                version=current.version,
                append=f"Concurrent line {tag}",
            )
            return "ok"
        except VersionConflictError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(attempt, ["a", "b", "c", "d"]))

    assert outcomes.count("ok") == 1
    assert outcomes.count("conflict") == 3


def test_remote_cannot_change_privacy_or_update_private_note(vault_dir: Path) -> None:
    idx, local_writer = _make_writer(vault_dir, client="local-agent", client_is_remote=False)
    _, remote_writer = _make_writer(vault_dir, client="claude-code", client_is_remote=True)

    pub = idx.read("guides/release-checklist.md", client_is_remote=True)
    with pytest.raises(WriteError, match="privacy"):
        remote_writer.update(
            "guides/release-checklist.md",
            version=pub.version,
            fields={"privacy": "private"},
        )

    priv = idx.read("personal/salary-notes.md", client_is_remote=False)
    with pytest.raises(NoteNotFound):
        remote_writer.update(
            "personal/salary-notes.md",
            version=priv.version,
            append="Tamper",
        )

    # Local client can change privacy.
    res = local_writer.update(
        "guides/release-checklist.md",
        version=pub.version,
        fields={"privacy": "private"},
    )
    assert res.path == "guides/release-checklist.md"
    with pytest.raises(NoteNotFound):
        idx.read("guides/release-checklist.md", client_is_remote=True)


def test_log_appends_to_existing_section_ignores_code_fence_and_creates_missing(
    vault_dir: Path,
) -> None:
    idx, writer = _make_writer(vault_dir)

    # Existing ## Log section.
    r1 = writer.log("cache-layer", "Bumped LRU capacity to 10k keys.")
    body1 = idx.read("cache-layer", client_is_remote=False).body
    assert "- 2026-04-15: Bumped LRU capacity to 10k keys." in body1

    # Missing ## Log section is created at the end, and fenced ## Log is ignored.
    writer.create(
        "notes/fenced.md",
        body="# Fenced Example\n\n```markdown\n## Log\n\n- fake\n```\n\n## Details\n\nBody.\n",
        type="note",
    )
    writer.log("notes/fenced.md", "Real log entry.")
    body2 = idx.read("notes/fenced.md", client_is_remote=False).body
    assert body2.endswith("## Log\n\n- 2026-04-15: Real log entry.\n")
    assert r1.version
