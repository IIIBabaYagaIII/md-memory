"""Tests for YAML frontmatter parsing, serialization, and config loading."""

from __future__ import annotations

from pathlib import Path

import pytest

from md_memory import frontmatter
from md_memory.config import ConfigError, load_config


def test_parse_valid_frontmatter_with_bom_and_crlf() -> None:
    raw = "\ufeff---\r\ntype: decision\r\ntags: [api, cache]\r\ncreated: 2026-03-01\r\n---\r\n# Title\r\n\r\nBody line.\r\n"
    parsed = frontmatter.parse(raw)

    assert parsed.has_frontmatter is True
    assert parsed.fields == {
        "type": "decision",
        "tags": ["api", "cache"],
        "created": "2026-03-01",
    }
    assert parsed.body == "# Title\n\nBody line.\n"


def test_parse_note_without_frontmatter() -> None:
    parsed = frontmatter.parse("# Heading\n\nPlain body.\n")

    assert parsed.has_frontmatter is False
    assert parsed.fields == {}
    assert parsed.body == "# Heading\n\nPlain body.\n"


def test_parse_empty_frontmatter_block() -> None:
    parsed = frontmatter.parse("---\n---\nHello\n")

    assert parsed.has_frontmatter is True
    assert parsed.fields == {}
    assert parsed.body == "Hello\n"


def test_parse_rejects_unclosed_frontmatter() -> None:
    with pytest.raises(frontmatter.FrontmatterError, match="Unclosed"):
        frontmatter.parse("---\ntype: note\n# Forgot closing fence\n")


def test_parse_rejects_non_mapping_frontmatter() -> None:
    with pytest.raises(frontmatter.FrontmatterError, match="mapping"):
        frontmatter.parse("---\n- just a list\n---\nBody\n")


def test_parse_rejects_duplicate_keys() -> None:
    with pytest.raises(frontmatter.FrontmatterError, match="Duplicate key"):
        frontmatter.parse("---\nprivacy: private\nprivacy: public\n---\nSecret\n")


def test_parse_rejects_yaml_aliases() -> None:
    with pytest.raises(frontmatter.FrontmatterError, match="aliases"):
        frontmatter.parse("---\na: &anchor [x, y]\nb: *anchor\n---\nBody\n")


def test_dump_and_set_line_preserve_style() -> None:
    dumped = frontmatter.dump(
        {
            "type": "guide",
            "tags": ["ops", "release"],
            "privacy": "public",
            "created": "2026-02-01",
            "empty": None,
        }
    )
    assert "created: 2026-02-01" in dumped
    assert "tags: [ops, release]" in dumped
    assert "empty:" in dumped
    assert "null" not in dumped

    updated = frontmatter.set_line(dumped, "updated", "2026-03-15")
    assert "updated: 2026-03-15" in updated
    replaced = frontmatter.set_line(updated, "updated", "2026-03-20")
    assert replaced.count("updated:") == 1
    assert "updated: 2026-03-20" in replaced


def test_load_config_resolves_relative_vault_and_client_remoteness(tmp_path: Path) -> None:
    vault_dir = tmp_path / "my-vault"
    vault_dir.mkdir()
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
vault: ./my-vault
default_remote: true
clients:
  local-agent:
    remote: false
  claude-code:
    remote: true
schema:
  types: [note, guide]
  statuses: [draft, active]
  default_privacy: public
git:
  auto_commit: false
log_section: Journal
""",
        encoding="utf-8",
    )

    cfg = load_config(cfg_file)
    assert cfg.vault == vault_dir.resolve()
    assert cfg.is_client_remote("local-agent") is False
    assert cfg.is_client_remote("claude-code") is True
    assert cfg.is_client_remote("unknown-client") is True
    assert cfg.is_client_remote("local-agent", override=True) is True
    assert cfg.schema.types == ("note", "guide")
    assert cfg.schema.statuses == ("draft", "active")
    assert cfg.git.auto_commit is False
    assert cfg.log_section == "Journal"


def test_load_config_rejects_missing_vault(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("default_remote: false\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Vault path is required"):
        load_config(cfg_file)
