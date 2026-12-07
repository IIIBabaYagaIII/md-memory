"""SQLite cache and full-text index over the Markdown vault."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from md_memory import frontmatter, privacy
from md_memory.config import SchemaConfig
from md_memory.filelock import WriteGuard, lock_path
from md_memory.vault import PathEscapeError, Vault

SCHEMA_VERSION = "1"
MAX_QUERY_LENGTH = 500
MAX_QUERY_WORDS = 30
_PUNCTUATION = ".,;:!?\"'()[]{}`"
_FTS_WEIGHTS = "0.0, 5.0, 3.0, 1.0"

_TABLES = (
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS notes (
        path      TEXT PRIMARY KEY,
        name      TEXT NOT NULL,
        name_key  TEXT NOT NULL,
        type      TEXT,
        status    TEXT,
        privacy   TEXT NOT NULL,
        created   TEXT,
        updated   TEXT,
        tags      TEXT NOT NULL,
        fields    TEXT NOT NULL,
        hash      TEXT NOT NULL,
        mtime     REAL NOT NULL,
        size      INTEGER NOT NULL,
        problems  TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS notes_by_name ON notes (name_key)",
    "CREATE INDEX IF NOT EXISTS notes_by_type_status ON notes (type, status)",
    "CREATE INDEX IF NOT EXISTS notes_by_privacy ON notes (privacy)",
    """CREATE TABLE IF NOT EXISTS note_tags (
        path    TEXT NOT NULL,
        tag     TEXT NOT NULL,
        tag_key TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS note_tags_by_key ON note_tags (tag_key)",
    "CREATE INDEX IF NOT EXISTS note_tags_by_path ON note_tags (path)",
    """CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
        path UNINDEXED, name, tags, body, tokenize = 'unicode61'
    )""",
)

_COLUMNS = "path, name, type, status, privacy, created, updated, tags, fields, hash, problems"


@dataclass(frozen=True)
class Note:
    path: str
    name: str
    type: str | None
    status: str | None
    privacy: str
    created: str | None
    updated: str | None
    tags: list[str]
    fields: dict[str, Any]
    hash: str
    problems: list[str]


@dataclass(frozen=True)
class NoteContent:
    path: str
    name: str
    version: str
    fields: dict[str, Any]
    body: str


@dataclass(frozen=True)
class SearchHit:
    note: Note
    snippet: str


@dataclass(frozen=True)
class NoteProblems:
    path: str
    problems: list[str]


@dataclass(frozen=True)
class VaultInfoData:
    vault: str
    client: str
    remote: bool
    notes: int
    types: dict[str, int]
    tags: list[str]
    commits: bool
    problems: list[NoteProblems]


class NoteNotFound(LookupError):
    """Raised when a note does not exist or is not visible to the caller."""


class AmbiguousNote(LookupError):
    """Raised when a bare note name matches multiple visible notes."""


class SearchError(ValueError):
    """Raised when a full-text search query is invalid."""


@dataclass
class _Record:
    path: PurePosixPath
    hash: str
    mtime: float
    size: int
    fields: dict[str, Any] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    body: str = ""
    problems: list[str] = field(default_factory=list)
    privacy: str = privacy.PRIVATE
    header_broken: bool = False

    def row(self) -> tuple[Any, ...]:
        def text(name: str) -> str | None:
            value = self.fields.get(name)
            return None if value is None else str(value)

        return (
            self.path.as_posix(),
            self.path.stem,
            self.path.stem.casefold(),
            text("type"),
            text("status"),
            self.privacy,
            text("created"),
            text("updated"),
            json.dumps(self.tags, ensure_ascii=False),
            json.dumps(self.fields, ensure_ascii=False),
            self.hash,
            self.mtime,
            self.size,
            json.dumps(self.problems, ensure_ascii=False),
        )


def _extract_tags(raw_tags: Any) -> tuple[list[str], str | None]:
    if raw_tags is None or raw_tags == "":
        return [], None
    if isinstance(raw_tags, str):
        items = [t.strip() for t in raw_tags.split(",") if t.strip()]
        return items, None
    if isinstance(raw_tags, list):
        tags: list[str] = []
        for item in raw_tags:
            if not isinstance(item, (str, int, float)) or isinstance(item, bool):
                return [], "frontmatter field 'tags' entries must be strings"
            cleaned = str(item).strip()
            if cleaned:
                tags.append(cleaned)
        return tags, None
    return [], "frontmatter field 'tags' must be a list of strings"


class Index:
    """SQLite cache of note metadata, tags, and FTS5 content."""

    def __init__(
        self,
        vault: Vault,
        *,
        schema: SchemaConfig | None = None,
        db_path: Path | None = None,
        guard: WriteGuard | None = None,
    ) -> None:
        self.vault = vault
        self.schema = schema or SchemaConfig()
        self.path = db_path or (vault.root / ".md-memory" / "index.sqlite")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._guard = guard or WriteGuard(lock_path(vault.root))
        if not self.path.exists():
            self._ensure_schema()

    def _ensure_schema(self) -> None:
        with self._guard():
            with closing(self._connect()) as con, con:
                _ensure_tables(con)

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=10)
        for attempt in range(50):
            try:
                con.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) or attempt == 49:
                    con.close()
                    raise
                time.sleep(0.1)
        return con

    def refresh(self) -> bool:
        """Rebuilds the index only if the vault fingerprint or schema version changed."""
        fingerprint = self.vault.fingerprint()
        _, stored = self._read_meta()
        if (
            stored.get("schema_version") == SCHEMA_VERSION
            and stored.get("fingerprint") == fingerprint
        ):
            return False
        with self._guard():
            _, stored = self._read_meta()
            if (
                stored.get("schema_version") == SCHEMA_VERSION
                and stored.get("fingerprint") == fingerprint
            ):
                return False
            self.rebuild(fingerprint)
        return True

    def _read_meta(self) -> tuple[bool, dict[str, str]]:
        for attempt in range(2):
            try:
                with closing(self._connect()) as con:
                    has_meta = con.execute(
                        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
                    ).fetchone()
                    stored = (
                        dict(con.execute("SELECT key, value FROM meta").fetchall()) if has_meta else {}
                    )
                return bool(has_meta), stored
            except sqlite3.OperationalError as exc:
                if attempt == 0 and ("no such table" in str(exc) or "locked" in str(exc)):
                    time.sleep(0.05)
                    continue
                raise
        return False, {}

    def rebuild(self, fingerprint: str | None = None) -> int:
        """Scans all vault notes and replaces the SQLite cache atomically."""
        if fingerprint is None:
            fingerprint = self.vault.fingerprint()
        records: list[_Record] = []
        for rel in self.vault.iter_notes():
            try:
                records.append(self._read_record(rel))
            except FileNotFoundError:
                continue

        with self._guard():
            with closing(self._connect()) as con, con:
                _ensure_tables(con)
                con.execute("DELETE FROM notes")
                con.execute("DELETE FROM note_tags")
                con.executemany(
                    f"INSERT INTO notes VALUES ({', '.join('?' * 14)})",
                    [r.row() for r in records],
                )
                con.executemany(
                    "INSERT INTO note_tags VALUES (?, ?, ?)",
                    [(r.path.as_posix(), tag, tag.casefold()) for r in records for tag in r.tags],
                )
                con.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('fingerprint', ?)",
                    (fingerprint,),
                )
                con.execute("DELETE FROM notes_fts")
                con.executemany(
                    "INSERT INTO notes_fts VALUES (?, ?, ?, ?)",
                    [(r.path.as_posix(), r.path.stem, " ".join(r.tags), r.body) for r in records],
                )
        return len(records)

    def _read_record(self, rel: Path) -> _Record:
        full = self.vault.root / rel
        raw = full.read_bytes()
        stat = full.stat()
        posix = PurePosixPath(rel.as_posix())
        record = _Record(
            path=posix,
            hash=hashlib.sha256(raw).hexdigest(),
            mtime=stat.st_mtime,
            size=stat.st_size,
        )
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            record.problems.append("file is not valid UTF-8")
            return record

        try:
            parsed = frontmatter.parse(text)
        except frontmatter.FrontmatterError as exc:
            record.problems.append(f"invalid frontmatter: {exc}")
            record.body = text
            record.header_broken = True
            record.privacy = privacy.effective_privacy({}, header_broken=True)
            return record

        record.fields = parsed.fields
        record.body = parsed.body
        tags, tag_err = _extract_tags(parsed.fields.get("tags"))
        if tag_err:
            record.problems.append(tag_err)
        record.tags = tags

        raw_privacy = parsed.fields.get("privacy")
        if raw_privacy is not None and raw_privacy != "" and raw_privacy not in privacy.VALID_PRIVACY:
            record.problems.append(f"invalid privacy value: {raw_privacy!r}")
        record.privacy = privacy.effective_privacy(
            parsed.fields,
            header_broken=False,
            default_privacy=self.schema.default_privacy,
        )

        if self.schema.types and parsed.fields.get("type") not in (None, ""):
            note_type = str(parsed.fields.get("type"))
            if note_type not in self.schema.types:
                record.problems.append(f"unknown type: {note_type!r}")
        if self.schema.statuses and parsed.fields.get("status") not in (None, ""):
            note_status = str(parsed.fields.get("status"))
            if note_status not in self.schema.statuses:
                record.problems.append(f"unknown status: {note_status!r}")
        return record

    def _select(self, where: str = "1", params: tuple[Any, ...] = ()) -> list[Note]:
        for attempt in range(2):
            try:
                with closing(self._connect()) as con:
                    rows = con.execute(
                        f"SELECT {_COLUMNS} FROM notes WHERE {where} ORDER BY path", params
                    ).fetchall()
                return [_note(row) for row in rows]
            except sqlite3.OperationalError as exc:
                if attempt == 0 and "no such table" in str(exc):
                    self._ensure_schema()
                    continue
                raise
        return []

    def count(self) -> int:
        for attempt in range(2):
            try:
                with closing(self._connect()) as con:
                    return int(con.execute("SELECT count(*) FROM notes").fetchone()[0])
            except sqlite3.OperationalError as exc:
                if attempt == 0 and "no such table" in str(exc):
                    self._ensure_schema()
                    continue
                raise
        return 0

    def notes(self) -> list[Note]:
        return self._select()

    def get(self, path: str) -> Note | None:
        found = self._select("path = ? COLLATE NOCASE", (path,))
        return found[0] if found else None

    def by_name(self, name: str) -> list[Note]:
        return self._select("name_key = ?", (name.casefold(),))

    def resolve(self, ref: str, *, client_is_remote: bool) -> Note:
        """Resolves a note by relative path or bare stem, enforcing client privacy."""
        cleaned = ref.strip()
        is_path_ref = (
            "/" in cleaned
            or "\\" in cleaned
            or ".." in cleaned
            or cleaned.startswith(".")
            or (len(cleaned) >= 2 and cleaned[0].isalpha() and cleaned[1] == ":")
        )
        if is_path_ref:
            posix, _ = self.vault.resolve_path(cleaned, require_md=True)
            note = self.get(posix.as_posix())
            if note is None or not privacy.is_visible(note.privacy, client_is_remote=client_is_remote):
                raise NoteNotFound(f"Note not found: {ref}")
            return note

        stem = cleaned[:-3] if cleaned.lower().endswith(".md") else cleaned
        matches = self.by_name(stem) if stem else []
        visible_matches = [
            n for n in matches if privacy.is_visible(n.privacy, client_is_remote=client_is_remote)
        ]
        if not visible_matches:
            raise NoteNotFound(f"Note not found: {ref}")
        if len(visible_matches) > 1:
            paths = ", ".join(n.path for n in visible_matches)
            raise AmbiguousNote(
                f"Multiple notes match {ref!r}: {paths}. Specify the relative path."
            )
        return visible_matches[0]

    def read(self, ref: str, *, client_is_remote: bool) -> NoteContent:
        """Reads a visible note from disk along with its current content hash version."""
        self.refresh()
        note = self.resolve(ref, client_is_remote=client_is_remote)
        _, full = self.vault.resolve_path(note.path, require_md=True)
        if full.is_symlink() or not full.is_file():
            raise NoteNotFound(f"Note not found: {ref}")
        raw = full.read_bytes()
        version = hashlib.sha256(raw).hexdigest()
        text = raw.decode("utf-8", errors="replace")
        try:
            parsed = frontmatter.parse(text)
            fields = parsed.fields
            body = parsed.body
        except frontmatter.FrontmatterError:
            fields = {}
            body = text
        return NoteContent(
            path=note.path,
            name=note.name,
            version=version,
            fields=fields,
            body=body,
        )

    def find(
        self,
        *,
        type: str | None = None,
        status: str | None = None,
        tag: str | None = None,
        folder: str | None = None,
        field: str | None = None,
        value: str | None = None,
        client_is_remote: bool,
        limit: int = 100,
    ) -> tuple[list[Note], int]:
        """Finds visible notes matching frontmatter metadata filters."""
        self.refresh()
        where: list[str] = ["1 = 1"]
        params: list[Any] = []
        if client_is_remote:
            where.append("privacy = ?")
            params.append(privacy.PUBLIC)
        if type:
            where.append("type = ?")
            params.append(type)
        if status:
            where.append("status = ?")
            params.append(status)
        if tag:
            where.append("path IN (SELECT path FROM note_tags WHERE tag_key = ?)")
            params.append(tag.strip().casefold())
        if folder:
            cleaned_folder = folder.strip().replace("\\", "/").strip("/")
            if cleaned_folder and cleaned_folder != ".":
                if ".." in cleaned_folder.split("/"):
                    raise PathEscapeError(f"Invalid folder path: {folder}")
                prefix = f"{cleaned_folder}/"
                where.append("path LIKE ? ESCAPE '\\'")
                params.append(_escape_like(prefix) + "%")

        candidates = self._select(" AND ".join(where), tuple(params))
        if field:
            candidates = [n for n in candidates if _field_matches(n.fields, field, value)]
        total = len(candidates)
        capped = candidates[: max(0, limit)]
        return capped, total

    def search(
        self,
        query: str,
        *,
        type: str | None = None,
        status: str | None = None,
        tag: str | None = None,
        client_is_remote: bool,
        limit: int = 50,
    ) -> tuple[list[SearchHit], int]:
        """Full-text searches visible notes using SQLite FTS5."""
        self.refresh()
        if len(query) > MAX_QUERY_LENGTH:
            raise SearchError(f"Query exceeds {MAX_QUERY_LENGTH} characters; shorten it.")
        terms = [t.strip(_PUNCTUATION) for t in query.split()]
        terms = [t for t in terms if t]
        if not terms:
            raise SearchError("Search query must not be empty.")
        if len(terms) > MAX_QUERY_WORDS:
            raise SearchError(f"Query exceeds {MAX_QUERY_WORDS} words; shorten it.")

        match_expr = " AND ".join('"' + t.replace('"', '""') + '"*' for t in terms)
        where: list[str] = ["notes_fts MATCH ?"]
        params: list[Any] = [match_expr]
        if client_is_remote:
            where.append("notes.privacy = ?")
            params.append(privacy.PUBLIC)
        if type:
            where.append("notes.type = ?")
            params.append(type)
        if status:
            where.append("notes.status = ?")
            params.append(status)
        if tag:
            where.append("notes.path IN (SELECT path FROM note_tags WHERE tag_key = ?)")
            params.append(tag.strip().casefold())

        qualified_cols = ", ".join(f"notes.{col.strip()}" for col in _COLUMNS.split(","))
        sql = (
            f"SELECT {qualified_cols}, notes_fts.body FROM notes_fts "
            "JOIN notes ON notes.path = notes_fts.path "
            f"WHERE {' AND '.join(where)} "
            f"ORDER BY bm25(notes_fts, {_FTS_WEIGHTS}), notes.path"
        )
        rows: list[tuple[Any, ...]] = []
        for attempt in range(2):
            try:
                with closing(self._connect()) as con:
                    rows = con.execute(sql, tuple(params)).fetchall()
                break
            except sqlite3.OperationalError as exc:
                if attempt == 0 and "no such table" in str(exc):
                    self._ensure_schema()
                    continue
                raise

        hits = [
            SearchHit(note=_note(row[:-1]), snippet=_snippet(row[-1], terms))
            for row in rows
        ]
        total = len(hits)
        return hits[: max(0, limit)], total

    def vault_info(
        self,
        *,
        client: str,
        client_is_remote: bool,
        commits_enabled: bool,
    ) -> VaultInfoData:
        """Returns vault summary statistics scoped strictly to notes visible to the client."""
        self.refresh()
        if client_is_remote:
            visible_notes = self._select("privacy = ?", (privacy.PUBLIC,))
        else:
            visible_notes = self.notes()

        type_counts: dict[str, int] = {}
        tag_set: set[str] = set()
        problems: list[NoteProblems] = []
        for note in visible_notes:
            key = note.type or "untyped"
            type_counts[key] = type_counts.get(key, 0) + 1
            tag_set.update(note.tags)
            if note.problems:
                problems.append(NoteProblems(path=note.path, problems=list(note.problems)))

        return VaultInfoData(
            vault=self.vault.root.name,
            client=client,
            remote=client_is_remote,
            notes=len(visible_notes),
            types=dict(sorted(type_counts.items())),
            tags=sorted(tag_set, key=str.casefold),
            commits=commits_enabled,
            problems=problems,
        )


def _note(row: tuple[Any, ...]) -> Note:
    path, name, type_, status, priv, created, updated, tags, fields, hash_, problems = row
    return Note(
        path=path,
        name=name,
        type=type_,
        status=status,
        privacy=priv,
        created=created,
        updated=updated,
        tags=json.loads(tags),
        fields=json.loads(fields),
        hash=hash_,
        problems=json.loads(problems),
    )


def _ensure_tables(con: sqlite3.Connection) -> None:
    has_meta = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    ).fetchone()
    if has_meta:
        row = con.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        if row is not None and row[0] != SCHEMA_VERSION:
            con.execute("DROP TABLE IF EXISTS notes")
            con.execute("DROP TABLE IF EXISTS note_tags")
            con.execute("DROP TABLE IF EXISTS notes_fts")
    for statement in _TABLES:
        con.execute(statement)
    con.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
        (SCHEMA_VERSION,),
    )


def _escape_like(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _field_matches(fields: dict[str, Any], key: str, expected: str | None) -> bool:
    if key not in fields:
        return False
    val = fields[key]
    if expected is None:
        if val is None or val == "":
            return False
        if isinstance(val, list) and len(val) == 0:
            return False
        return True
    if isinstance(val, list):
        return any(str(item) == expected for item in val)
    return val is not None and str(val) == expected


def _snippet(body: str, terms: list[str], width: int = 160) -> str:
    """Extracts a compact snippet centered around the first matching search term."""
    text = " ".join(body.split())
    if not text:
        return ""
    lower = text.lower()
    positions = [pos for pos in (lower.find(term.lower()) for term in terms) if pos >= 0]
    if not positions:
        return text[:width] + ("..." if len(text) > width else "")
    start = max(0, min(positions) - width // 3)
    end = min(len(text), start + width)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(text) else ""
    return f"{prefix}{text[start:end]}{suffix}"
