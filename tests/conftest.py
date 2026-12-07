"""Shared pytest fixtures for md-memory tests (synthetic vaults in tmp_path)."""

from __future__ import annotations

from pathlib import Path

import pytest

from md_memory.config import SchemaConfig
from md_memory.index import Index
from md_memory.vault import Vault


def write_note(root: Path, rel_path: str, content: str) -> Path:
    """Writes a synthetic Markdown note under the given vault root."""
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


@pytest.fixture
def vault_dir(tmp_path: Path) -> Path:
    """Creates a synthetic vault with public, private, and ambiguous notes."""
    root = tmp_path / "vault"
    root.mkdir()

    write_note(
        root,
        "architecture/cache-layer.md",
        """---
type: decision
status: active
tags: [backend, caching, redis]
privacy: public
created: 2026-02-14
updated: 2026-03-01
---
# Cache Layer Decision

Use Redis for shared session state and in-memory LRU for hot lookups.

## Log

- 2026-02-14: Proposal approved.
""",
    )
    write_note(
        root,
        "guides/release-checklist.md",
        """---
type: guide
status: active
tags: [release, ops]
privacy: public
created: 2026-01-20
updated: 2026-02-28
---
# Release Checklist

Verify automated tests and changelog entries before tagging.

## Log

- 2026-01-20: Initial draft.
""",
    )
    write_note(
        root,
        "meetings/2026-03-10-api-sync.md",
        """---
type: meeting
status: done
tags: [api, backend]
privacy: public
created: 2026-03-10
updated: 2026-03-10
---
# API Sync Meeting

Switch list endpoints to cursor pagination in v2.
""",
    )
    write_note(
        root,
        "personal/salary-notes.md",
        """---
type: note
status: draft
tags: [personal, finance]
privacy: private
created: 2026-03-05
updated: 2026-03-05
---
# Compensation Notes

Confidential compensation review and bonus breakdown.
""",
    )
    write_note(
        root,
        "notes/summary.md",
        """---
type: note
status: active
tags: [team]
privacy: public
---
# Public Summary

Shared team summary visible to all clients.
""",
    )
    write_note(
        root,
        "personal/summary.md",
        """---
type: note
status: draft
tags: [personal]
privacy: private
---
# Private Summary

Private summary hidden from remote clients.
""",
    )
    write_note(
        root,
        "notes/no-frontmatter.md",
        """# Plain Markdown Note

No YAML header here, inherits default privacy.
""",
    )
    return root


@pytest.fixture
def vault(vault_dir: Path) -> Vault:
    return Vault(vault_dir)


@pytest.fixture
def index(vault: Vault) -> Index:
    idx = Index(
        vault,
        schema=SchemaConfig(
            types=("note", "guide", "decision", "meeting", "reference"),
            statuses=("draft", "active", "done", "archived"),
        ),
    )
    idx.refresh()
    return idx
