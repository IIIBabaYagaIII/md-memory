"""Configuration loader for md-memory."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_FIELDS: tuple[str, ...] = ("type", "status", "tags", "privacy", "created", "updated")
DEFAULT_IGNORE_DIRS: tuple[str, ...] = (".git", ".obsidian", ".trash", ".md-memory", "node_modules")


class ConfigError(ValueError):
    """Configuration file is missing or invalid."""


@dataclass(frozen=True)
class SchemaConfig:
    fields: tuple[str, ...] = DEFAULT_FIELDS
    types: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ()
    default_privacy: str = "public"


@dataclass(frozen=True)
class GitConfig:
    auto_commit: bool = True


@dataclass(frozen=True)
class Config:
    vault: Path
    clients: dict[str, bool] = field(default_factory=dict)
    default_remote: bool = True
    schema: SchemaConfig = field(default_factory=SchemaConfig)
    git: GitConfig = field(default_factory=GitConfig)
    log_section: str = "Log"
    ignore_dirs: frozenset[str] = frozenset(DEFAULT_IGNORE_DIRS)

    def is_client_remote(self, client: str, *, override: bool | None = None) -> bool:
        """Determines whether a client is treated as remote (cannot see private notes)."""
        if override is not None:
            return override
        if client in self.clients:
            return self.clients[client]
        return self.default_remote


def _str_tuple(value: Any, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise ConfigError(f"Config '{name}' must be a list of non-empty strings")
    return tuple(item.strip() for item in value)


def _parse_clients(raw: Any) -> dict[str, bool]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError("Config 'clients' must be a mapping")
    parsed: dict[str, bool] = {}
    for client_name, entry in raw.items():
        if not isinstance(client_name, str) or not client_name.strip():
            raise ConfigError("Client names in 'clients' must be non-empty strings")
        if isinstance(entry, bool):
            parsed[client_name.strip()] = entry
        elif isinstance(entry, dict) and isinstance(entry.get("remote"), bool):
            parsed[client_name.strip()] = entry["remote"]
        else:
            raise ConfigError(f"Client '{client_name}' must specify a boolean 'remote' field")
    return parsed


def load_config(path: Path | None = None, *, vault_override: Path | None = None) -> Config:
    """Loads configuration from YAML and applies optional CLI vault override."""
    data: dict[str, Any] = {}
    base_dir = Path.cwd()

    if path is not None:
        cfg_path = path.expanduser()
        if not cfg_path.is_file():
            raise ConfigError(f"Config file not found: {cfg_path}")
        try:
            loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise ConfigError(f"Could not read config {cfg_path}: {exc}") from exc
        if loaded is not None and not isinstance(loaded, dict):
            raise ConfigError(f"Config {cfg_path} must be a YAML mapping")
        data = loaded or {}
        base_dir = cfg_path.resolve().parent

    if vault_override is not None:
        vault_path = vault_override.expanduser().resolve()
    else:
        raw_vault = data.get("vault")
        if not isinstance(raw_vault, str) or not raw_vault.strip():
            raise ConfigError("Vault path is required (set --vault, MD_MEMORY_VAULT, or 'vault' in config)")
        candidate = Path(raw_vault.strip()).expanduser()
        vault_path = candidate.resolve() if candidate.is_absolute() else (base_dir / candidate).resolve()

    default_remote = data.get("default_remote", True)
    if not isinstance(default_remote, bool):
        raise ConfigError("Config 'default_remote' must be a boolean")

    raw_schema = data.get("schema") or {}
    if not isinstance(raw_schema, dict):
        raise ConfigError("Config 'schema' must be a mapping")
    fields = _str_tuple(raw_schema.get("fields"), "schema.fields") if "fields" in raw_schema else DEFAULT_FIELDS
    types = _str_tuple(raw_schema.get("types"), "schema.types")
    statuses = _str_tuple(raw_schema.get("statuses"), "schema.statuses")
    default_privacy = raw_schema.get("default_privacy", "public")
    if default_privacy not in ("public", "private"):
        raise ConfigError("Config 'schema.default_privacy' must be 'public' or 'private'")
    schema = SchemaConfig(fields=fields, types=types, statuses=statuses, default_privacy=default_privacy)

    raw_git = data.get("git") or {}
    if not isinstance(raw_git, dict):
        raise ConfigError("Config 'git' must be a mapping")
    auto_commit = raw_git.get("auto_commit", True)
    if not isinstance(auto_commit, bool):
        raise ConfigError("Config 'git.auto_commit' must be a boolean")
    git = GitConfig(auto_commit=auto_commit)

    log_section = data.get("log_section", "Log")
    if not isinstance(log_section, str) or not log_section.strip():
        raise ConfigError("Config 'log_section' must be a non-empty string")

    if "ignore_dirs" in data:
        ignore_dirs = frozenset(_str_tuple(data.get("ignore_dirs"), "ignore_dirs"))
    else:
        ignore_dirs = frozenset(DEFAULT_IGNORE_DIRS)

    return Config(
        vault=vault_path,
        clients=_parse_clients(data.get("clients")),
        default_remote=default_remote,
        schema=schema,
        git=git,
        log_section=log_section.strip(),
        ignore_dirs=ignore_dirs,
    )
