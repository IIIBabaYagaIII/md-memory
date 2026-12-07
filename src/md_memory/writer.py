"""Atomic note creation, version-checked updates, and section logging."""

from __future__ import annotations

import datetime
import functools
import hashlib
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from md_memory import frontmatter, privacy
from md_memory.commits import Committer
from md_memory.config import SchemaConfig
from md_memory.filelock import WriteBusy
from md_memory.index import Index
from md_memory.vault import Vault

MAX_NOTE_CHARS = 200_000
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^(```|~~~)")


class WriteError(ValueError):
    """Raised when a write operation violates vault rules or validation."""


class VersionConflictError(WriteError):
    """Raised when the note changed on disk since the caller read it."""


@dataclass(frozen=True)
class WriteResult:
    path: str
    version: str
    commit: str | None = None
    warning: str | None = None


def _serialized(method: Callable[..., WriteResult]) -> Callable[..., WriteResult]:
    @functools.wraps(method)
    def wrapper(self: Writer, *args: Any, **kwargs: Any) -> WriteResult:
        try:
            with self._guard():
                return method(self, *args, **kwargs)
        except WriteBusy as exc:
            raise WriteError(str(exc)) from None

    return wrapper


class Writer:
    """Performs atomic, lock-serialized writes with optional git commits."""

    def __init__(
        self,
        vault: Vault,
        index: Index,
        *,
        client: str,
        client_is_remote: bool,
        schema: SchemaConfig | None = None,
        log_section: str = "Log",
        committer: Committer | None = None,
        today: Callable[..., datetime.date] = datetime.date.today,
    ) -> None:
        self.vault = vault
        self.index = index
        self.client = client
        self.client_is_remote = client_is_remote
        self.schema = schema or SchemaConfig()
        self.log_section = log_section
        self.committer = committer
        self.today = today
        self._guard = index._guard

    def _finish(self, rel_path: str, data: bytes, message: str) -> WriteResult:
        commit_hash = (
            self.committer.commit(rel_path, self.client, message) if self.committer else None
        )
        warning: str | None = None
        if commit_hash is None and self.committer is not None and self.committer.enabled:
            reason = self.committer.last_error or "unknown git error"
            warning = f"Note saved, but git commit failed: {reason}"
        return WriteResult(path=rel_path, version=_hash(data), commit=commit_hash, warning=warning)

    def _validate_schema_fields(self, fields: dict[str, Any]) -> None:
        note_type = fields.get("type")
        if self.schema.types and note_type not in (None, ""):
            if str(note_type) not in self.schema.types:
                allowed = ", ".join(self.schema.types)
                raise WriteError(f"Invalid type {note_type!r}; allowed: {allowed}")

        note_status = fields.get("status")
        if self.schema.statuses and note_status not in (None, ""):
            if str(note_status) not in self.schema.statuses:
                allowed = ", ".join(self.schema.statuses)
                raise WriteError(f"Invalid status {note_status!r}; allowed: {allowed}")

        tags = fields.get("tags")
        if tags is not None and tags != "":
            if not isinstance(tags, list) or not all(
                isinstance(t, str) and t.strip() for t in tags
            ):
                raise WriteError("Field 'tags' must be a list of non-empty strings")

        priv = fields.get("privacy")
        if priv is not None and priv != "" and priv not in privacy.VALID_PRIVACY:
            raise WriteError("Field 'privacy' must be 'public' or 'private'")

    @_serialized
    def create(
        self,
        path: str,
        body: str = "",
        *,
        title: str | None = None,
        type: str | None = None,
        status: str | None = None,
        tags: list[str] | None = None,
        privacy_value: str | None = None,
        fields: dict[str, Any] | None = None,
    ) -> WriteResult:
        """Creates a new Markdown note atomically with YAML frontmatter."""
        self.index.refresh()
        posix, full_path = self.vault.resolve_path(path, require_md=True)
        if full_path.exists():
            raise WriteError(f"Note already exists: {posix.as_posix()}")

        merged: dict[str, Any] = dict(fields or {})
        if type is not None:
            merged["type"] = type
        if status is not None:
            merged["status"] = status
        if tags is not None:
            merged["tags"] = list(tags)
        if privacy_value is not None:
            merged["privacy"] = privacy_value
        elif "privacy" not in merged or merged["privacy"] in (None, ""):
            merged["privacy"] = self.schema.default_privacy

        self._validate_schema_fields(merged)
        effective_priv = merged.get("privacy")
        if self.client_is_remote and effective_priv != privacy.PUBLIC:
            raise WriteError("Remote clients cannot create private notes.")

        today_iso = self.today().isoformat()
        merged.setdefault("created", today_iso)
        merged["updated"] = today_iso

        body_text = body.replace("\r\n", "\n")
        if title and title.strip():
            clean_title = " ".join(title.split())
            if not body_text.lstrip().startswith("# "):
                if body_text.strip():
                    body_text = f"# {clean_title}\n\n{body_text.lstrip(chr(10))}"
                else:
                    body_text = f"# {clean_title}\n"

        raw_fm = frontmatter.dump(merged)
        text_out = _ensure_newline(frontmatter.compose(raw_fm, body_text))
        if len(text_out) > MAX_NOTE_CHARS:
            raise WriteError(f"Note exceeds {MAX_NOTE_CHARS} characters.")

        data = text_out.encode("utf-8")
        _create_file(full_path, data)
        self.index.refresh()
        return self._finish(posix.as_posix(), data, f"Create {posix.as_posix()}")

    @_serialized
    def update(
        self,
        ref: str,
        version: str,
        *,
        body: str | None = None,
        fields: dict[str, Any] | None = None,
        append: str | None = None,
    ) -> WriteResult:
        """Updates an existing note if its on-disk content hash matches `version`."""
        if body is None and fields is None and append is None:
            raise WriteError("Specify at least one of: body, fields, or append.")
        if body is not None and append is not None:
            raise WriteError("Specify either body or append, not both.")

        self.index.refresh()
        note = self.index.resolve(ref, client_is_remote=self.client_is_remote)
        _, full_path = self.vault.resolve_path(note.path, require_md=True)
        raw_bytes = full_path.read_bytes()
        if _hash(raw_bytes) != version:
            raise VersionConflictError(
                f"Version conflict for {note.path}: note changed since it was read. Re-read and retry."
            )

        text = raw_bytes.decode("utf-8")
        parts = frontmatter.split(text)
        try:
            parsed = frontmatter.parse(text)
        except frontmatter.FrontmatterError as exc:
            raise WriteError(f"Cannot update note with invalid frontmatter: {exc}") from None

        today_iso = self.today().isoformat()
        if fields is not None:
            if not isinstance(fields, dict):
                raise WriteError("Parameter 'fields' must be a mapping.")
            new_fields = dict(parsed.fields)
            for key, val in fields.items():
                if key == "privacy" and self.client_is_remote:
                    raise WriteError("Remote clients cannot change note privacy.")
                if val is None:
                    new_fields.pop(key, None)
                else:
                    new_fields[str(key)] = val
            new_fields["updated"] = today_iso
            self._validate_schema_fields(new_fields)
            raw_fm: str | None = frontmatter.dump(new_fields)
        elif parts.raw is not None:
            raw_fm = frontmatter.set_line(parts.raw, "updated", today_iso)
        else:
            raw_fm = None

        if body is not None:
            new_body = body.replace("\r\n", "\n")
        elif append is not None:
            addition = append.replace("\r\n", "\n").strip("\n")
            if parsed.body.strip():
                new_body = parsed.body.rstrip("\n") + "\n\n" + addition + "\n"
            else:
                new_body = addition + "\n"
        else:
            new_body = parsed.body

        text_out = frontmatter.compose(raw_fm, new_body) if raw_fm is not None else new_body
        text_out = _ensure_newline(text_out)
        if len(text_out) > MAX_NOTE_CHARS:
            raise WriteError(f"Note exceeds {MAX_NOTE_CHARS} characters.")

        data = text_out.encode("utf-8")
        _replace_file(full_path, data)
        self.index.refresh()
        return self._finish(note.path, data, f"Update {note.path}")

    @_serialized
    def log(
        self,
        ref: str,
        entry: str,
        *,
        section: str | None = None,
        version: str | None = None,
    ) -> WriteResult:
        """Appends a timestamped single-line entry to a Markdown section."""
        cleaned_entry = entry.strip()
        if not cleaned_entry:
            raise WriteError("Log entry must not be empty.")
        if "\n" in cleaned_entry or "\r" in cleaned_entry:
            raise WriteError("Log entry must be a single line.")

        target_section = (section or self.log_section).strip()
        if not target_section:
            raise WriteError("Section name must not be empty.")

        self.index.refresh()
        note = self.index.resolve(ref, client_is_remote=self.client_is_remote)
        _, full_path = self.vault.resolve_path(note.path, require_md=True)
        raw_bytes = full_path.read_bytes()
        if version is not None and _hash(raw_bytes) != version:
            raise VersionConflictError(
                f"Version conflict for {note.path}: note changed since it was read. Re-read and retry."
            )

        text = raw_bytes.decode("utf-8")
        parts = frontmatter.split(text)
        today_iso = self.today().isoformat()
        formatted = (
            cleaned_entry if cleaned_entry.startswith("- ") else f"- {today_iso}: {cleaned_entry}"
        )

        new_body = _append_to_section(parts.body, target_section, formatted)
        raw_fm = (
            frontmatter.set_line(parts.raw, "updated", today_iso)
            if parts.raw is not None
            else None
        )
        text_out = frontmatter.compose(raw_fm, new_body) if raw_fm is not None else new_body
        text_out = _ensure_newline(text_out)
        if len(text_out) > MAX_NOTE_CHARS:
            raise WriteError(f"Note exceeds {MAX_NOTE_CHARS} characters.")

        data = text_out.encode("utf-8")
        _replace_file(full_path, data)
        self.index.refresh()
        return self._finish(note.path, data, f"Log to {note.path}")


def _find_section(body: str, section: str) -> tuple[int, int] | None:
    lines = body.split("\n")
    target = section.casefold()
    in_code = False
    for idx, line in enumerate(lines):
        if _FENCE_RE.match(line):
            in_code = not in_code
            continue
        if in_code:
            continue
        m = _HEADING_RE.match(line)
        if m and m.group(2).strip().casefold() == target:
            return idx, len(m.group(1))
    return None


def _append_to_section(body: str, section: str, line_text: str) -> str:
    found = _find_section(body, section)
    if found is None:
        if body.strip():
            return body.rstrip("\n") + f"\n\n## {section}\n\n{line_text}\n"
        return f"## {section}\n\n{line_text}\n"

    start, level = found
    lines = body.split("\n")
    end = len(lines)
    in_code = False
    for j in range(start + 1, len(lines)):
        if _FENCE_RE.match(lines[j]):
            in_code = not in_code
            continue
        if in_code:
            continue
        m = _HEADING_RE.match(lines[j])
        if m and len(m.group(1)) <= level:
            end = j
            break

    insert_at = end
    while insert_at > start + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1

    block = [line_text]
    if insert_at == start + 1:
        block = [""] + block
    if end < len(lines) and insert_at == end:
        block = block + [""]
    lines[insert_at:insert_at] = block
    return "\n".join(lines)


def _ensure_newline(text: str) -> str:
    return text if text.endswith("\n") else text + "\n"


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _temp_path(path: Path) -> Path:
    return path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")


def _write_temp(path: Path, data: bytes) -> Path:
    tmp = _temp_path(path)
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    return tmp


def _replace_file(path: Path, data: bytes) -> None:
    tmp = _write_temp(path, data)
    os.replace(tmp, path)


def _create_file(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _write_temp(path, data)
    try:
        if os.name == "nt":
            os.rename(tmp, path)
        else:
            os.link(tmp, path)
            os.unlink(tmp)
    except FileExistsError:
        tmp.unlink(missing_ok=True)
        raise WriteError(f"Note already exists: {path.name}") from None
