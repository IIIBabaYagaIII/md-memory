"""Vault traversal, fingerprinting, and strict path boundary enforcement."""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

log = logging.getLogger("md_memory")

DEFAULT_IGNORE_DIRS: frozenset[str] = frozenset(
    {".git", ".obsidian", ".trash", ".md-memory", "node_modules"}
)


class VaultError(ValueError):
    """Vault directory is invalid or inaccessible."""


class PathEscapeError(VaultError):
    """Requested path escapes the vault root or points into an ignored/symlinked location."""


def is_ignored_dir(name: str, ignore_dirs: frozenset[str] = DEFAULT_IGNORE_DIRS) -> bool:
    """Returns True for dot-directories and explicitly ignored directory names."""
    return name.startswith(".") or name in ignore_dirs


class Vault:
    def __init__(self, root: Path, ignore_dirs: frozenset[str] = DEFAULT_IGNORE_DIRS) -> None:
        self.root = root.resolve()
        self.ignore_dirs = ignore_dirs
        if not self.root.is_dir():
            raise VaultError(f"Vault directory not found: {self.root}")

    def resolve_path(self, rel_path: str, *, require_md: bool = True) -> tuple[PurePosixPath, Path]:
        """Validates and resolves a relative note path strictly inside the vault root."""
        raw = rel_path.strip()
        if not raw:
            raise PathEscapeError("Note path must not be empty")
        if "\x00" in raw:
            raise PathEscapeError("Note path contains null bytes")
        if len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":":
            raise PathEscapeError(f"Absolute drive paths are not allowed: {rel_path}")
        if raw.startswith(("/", "\\")):
            raise PathEscapeError(f"Absolute paths are not allowed: {rel_path}")

        slashed = raw.replace("\\", "/")
        while slashed.startswith("./"):
            slashed = slashed[2:]
        if not slashed:
            raise PathEscapeError("Note path must not be empty")

        parts = slashed.split("/")
        for seg in parts:
            if not seg or seg in (".", ".."):
                raise PathEscapeError(f"Invalid path segment in '{rel_path}'")
            if seg.startswith(".") or seg in self.ignore_dirs:
                raise PathEscapeError(f"Access to hidden or ignored directory is forbidden: {rel_path}")

        normalized = "/".join(parts)
        if require_md and not normalized.lower().endswith(".md"):
            normalized += ".md"
        elif require_md and not normalized.endswith(".md"):
            normalized = normalized[:-3] + ".md"

        posix = PurePosixPath(normalized)
        cur = self.root
        for part in posix.parts:
            cur = cur / part
            if cur.is_symlink():
                raise PathEscapeError(f"Symlinks are not allowed inside the vault: {rel_path}")

        resolved = cur.resolve()
        if resolved == self.root or not resolved.is_relative_to(self.root):
            raise PathEscapeError(f"Path escapes vault root: {rel_path}")
        return posix, resolved

    def _walk_md_files(self) -> Iterator[tuple[Path, bool]]:
        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            dirnames[:] = sorted(
                d for d in dirnames if not is_ignored_dir(d, self.ignore_dirs)
            )
            for name in sorted(filenames):
                if name.endswith(".md"):
                    full = Path(dirpath, name)
                    yield full.relative_to(self.root), full.is_symlink()

    def iter_notes(self) -> Iterator[Path]:
        """Yields relative paths of all non-symlink Markdown files in stable sorted order."""
        for rel, is_symlink in self._walk_md_files():
            if is_symlink:
                log.warning("Skipping symlinked note: %s", rel.as_posix())
                continue
            full = (self.root / rel).resolve()
            if not full.is_relative_to(self.root):
                log.warning("Skipping note outside vault root: %s", rel.as_posix())
                continue
            yield rel

    def iter_symlinks(self) -> Iterator[Path]:
        """Yields relative paths of Markdown files that are symlinks."""
        for rel, is_symlink in self._walk_md_files():
            if is_symlink:
                yield rel

    def fingerprint(self) -> str:
        """Computes a fast stat-based fingerprint across all indexed Markdown files."""
        digest = hashlib.sha256()
        for rel in self.iter_notes():
            try:
                stat = (self.root / rel).stat()
            except FileNotFoundError:
                continue
            digest.update(f"{rel.as_posix()}\0{stat.st_mtime_ns}\0{stat.st_size}\n".encode())
        return digest.hexdigest()
