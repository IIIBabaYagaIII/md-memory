"""Stdio MCP server exposing persistent Markdown vault memory."""

from __future__ import annotations

import argparse
import datetime
import functools
import logging
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel

from md_memory import __version__
from md_memory.commits import Committer
from md_memory.config import Config, ConfigError, load_config
from md_memory.filelock import WriteGuard, lock_path
from md_memory.frontmatter import FrontmatterError
from md_memory.index import AmbiguousNote, Index, Note, NoteNotFound, SearchError
from md_memory.vault import PathEscapeError, Vault, VaultError
from md_memory.writer import WriteError, Writer

log = logging.getLogger("md_memory")

INSTRUCTIONS = (
    "Persistent Markdown memory server (Obsidian-compatible). "
    "Use vault_info to inspect the vault, find to query by frontmatter fields, "
    "search for full-text keyword queries, and read to load a note and its version hash. "
    "Use create for new notes, update (passing the version from read) to modify notes safely, "
    "and log to append dated entries to a section. "
    "Notes marked privacy: private are hidden from remote clients."
)


class NoteBriefOut(BaseModel):
    path: str
    name: str
    type: str | None
    status: str | None
    privacy: str
    created: str | None
    updated: str | None
    tags: list[str]


class NoteProblemsOut(BaseModel):
    path: str
    problems: list[str]


class VaultInfoOut(BaseModel):
    vault: str
    client: str
    remote: bool
    notes: int
    types: dict[str, int]
    tags: list[str]
    commits: bool
    problems: list[NoteProblemsOut]


class NoteOut(BaseModel):
    path: str
    name: str
    version: str
    fields: dict[str, Any]
    body: str


class FindOut(BaseModel):
    notes: list[NoteBriefOut]
    total: int


class SearchHitOut(BaseModel):
    note: NoteBriefOut
    snippet: str


class SearchOut(BaseModel):
    hits: list[SearchHitOut]
    total: int


class WriteOut(BaseModel):
    path: str
    version: str
    commit: str | None = None
    warning: str | None = None


def _brief(note: Note) -> NoteBriefOut:
    return NoteBriefOut(
        path=note.path,
        name=note.name,
        type=note.type,
        status=note.status,
        privacy=note.privacy,
        created=note.created,
        updated=note.updated,
        tags=list(note.tags),
    )


def _handled(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except (
            NoteNotFound,
            AmbiguousNote,
            SearchError,
            PathEscapeError,
            WriteError,
            FrontmatterError,
            VaultError,
        ) as exc:
            raise ToolError(str(exc)) from None

    return wrapper


def build_server(
    config: Config,
    *,
    client: str = "mcp-client",
    remote_override: bool | None = None,
    db_path: Path | None = None,
    auto_commit: bool | None = None,
    today: Callable[..., datetime.date] = datetime.date.today,
) -> MCPServer:
    """Builds a configured MCPServer instance bound to the vault."""
    client_is_remote = config.is_client_remote(client, override=remote_override)
    vault = Vault(config.vault, ignore_dirs=config.ignore_dirs)
    guard = WriteGuard(lock_path(vault.root))
    index = Index(vault, schema=config.schema, db_path=db_path, guard=guard)
    commit_enabled = config.git.auto_commit if auto_commit is None else auto_commit
    committer = Committer(vault.root, enabled=commit_enabled)
    writer = Writer(
        vault,
        index,
        client=client,
        client_is_remote=client_is_remote,
        schema=config.schema,
        log_section=config.log_section,
        committer=committer,
        today=today,
    )

    server = MCPServer(name="md-memory", version=__version__, instructions=INSTRUCTIONS)

    def tool() -> Callable[..., Any]:
        def register(fn: Callable[..., Any]) -> Callable[..., Any]:
            wrapped = _handled(fn)
            server.tool(name=fn.__name__)(wrapped)
            return fn

        return register

    @tool()
    def vault_info() -> VaultInfoOut:
        """Returns summary counts, available tags, git commit status, and visible note problems."""
        info = index.vault_info(
            client=client,
            client_is_remote=client_is_remote,
            commits_enabled=committer.enabled,
        )
        return VaultInfoOut(
            vault=info.vault,
            client=info.client,
            remote=info.remote,
            notes=info.notes,
            types=info.types,
            tags=info.tags,
            commits=info.commits,
            problems=[NoteProblemsOut(path=p.path, problems=p.problems) for p in info.problems],
        )

    @tool()
    def read(note: str) -> NoteOut:
        """Reads a note by relative path or stem name and returns frontmatter, body, and version hash."""
        content = index.read(note, client_is_remote=client_is_remote)
        return NoteOut(
            path=content.path,
            name=content.name,
            version=content.version,
            fields=content.fields,
            body=content.body,
        )

    @tool()
    def find(
        type: str | None = None,
        status: str | None = None,
        tag: str | None = None,
        folder: str | None = None,
        field: str | None = None,
        value: str | None = None,
        limit: int = 100,
    ) -> FindOut:
        """Finds notes matching frontmatter metadata filters."""
        notes, total = index.find(
            type=type,
            status=status,
            tag=tag,
            folder=folder,
            field=field,
            value=value,
            client_is_remote=client_is_remote,
            limit=limit,
        )
        return FindOut(notes=[_brief(n) for n in notes], total=total)

    @tool()
    def search(
        query: str,
        type: str | None = None,
        status: str | None = None,
        tag: str | None = None,
        limit: int = 50,
    ) -> SearchOut:
        """Full-text searches visible notes with optional metadata filters."""
        hits, total = index.search(
            query,
            type=type,
            status=status,
            tag=tag,
            client_is_remote=client_is_remote,
            limit=limit,
        )
        return SearchOut(
            hits=[SearchHitOut(note=_brief(h.note), snippet=h.snippet) for h in hits],
            total=total,
        )

    @tool()
    def create(
        path: str,
        body: str = "",
        title: str | None = None,
        type: str | None = None,
        status: str | None = None,
        tags: list[str] | None = None,
        privacy: str | None = None,
        fields: dict[str, Any] | None = None,
    ) -> WriteOut:
        """Creates a new Markdown note atomically with YAML frontmatter."""
        res = writer.create(
            path,
            body=body,
            title=title,
            type=type,
            status=status,
            tags=tags,
            privacy_value=privacy,
            fields=fields,
        )
        return WriteOut(path=res.path, version=res.version, commit=res.commit, warning=res.warning)

    @tool()
    def update(
        note: str,
        version: str,
        body: str | None = None,
        fields: dict[str, Any] | None = None,
        append: str | None = None,
    ) -> WriteOut:
        """Updates a note only if its current version hash matches the provided version."""
        res = writer.update(note, version, body=body, fields=fields, append=append)
        return WriteOut(path=res.path, version=res.version, commit=res.commit, warning=res.warning)

    @tool()
    def log(
        note: str,
        entry: str,
        section: str | None = None,
        version: str | None = None,
    ) -> WriteOut:
        """Appends a dated single-line entry to a Markdown section (defaults to the configured log section)."""
        res = writer.log(note, entry, section=section, version=version)
        return WriteOut(path=res.path, version=res.version, commit=res.commit, warning=res.warning)

    return server


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="md-memory",
        description="MCP server giving AI agents persistent memory over a Markdown vault.",
    )
    parser.add_argument(
        "--vault",
        default=os.environ.get("MD_MEMORY_VAULT"),
        help="Path to the Markdown vault directory (or set MD_MEMORY_VAULT)",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("MD_MEMORY_CONFIG"),
        help="Path to YAML config file (or set MD_MEMORY_CONFIG)",
    )
    parser.add_argument(
        "--client",
        default="mcp-client",
        help="Client identifier used for privacy policy lookup and git commit author",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--remote",
        action="store_true",
        help="Force remote client mode (hide notes marked privacy: private)",
    )
    mode_group.add_argument(
        "--local",
        action="store_true",
        help="Force local client mode (allow access to private notes)",
    )
    parser.add_argument(
        "--no-git",
        action="store_true",
        help="Disable automatic git commits for this server session",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")

    args = parse_args(argv)
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    config_path = Path(args.config) if args.config else None
    vault_override = Path(args.vault) if args.vault else None

    try:
        config = load_config(config_path, vault_override=vault_override)
    except ConfigError as exc:
        log.error("%s", exc)
        sys.exit(2)

    remote_override: bool | None = None
    if args.remote:
        remote_override = True
    elif args.local:
        remote_override = False

    auto_commit = False if args.no_git else None

    try:
        server = build_server(
            config,
            client=args.client,
            remote_override=remote_override,
            auto_commit=auto_commit,
        )
    except VaultError as exc:
        log.error("%s", exc)
        sys.exit(2)

    log.info(
        "md-memory %s ready: vault=%s client=%s remote=%s",
        __version__,
        config.vault,
        args.client,
        config.is_client_remote(args.client, override=remote_override),
    )
    server.run()
