"""End-to-end tests for the MCP server tools, stdio transport, and CLI."""

from __future__ import annotations

import asyncio
import datetime
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from mcp import Client, StdioServerParameters

from md_memory.config import Config, GitConfig, SchemaConfig
from md_memory.server import build_server

EXPECTED_TOOLS = [
    "vault_info",
    "read",
    "find",
    "search",
    "create",
    "update",
    "log",
]

PACKAGE_SRC = Path(__file__).resolve().parents[1] / "src"


class Result:
    def __init__(self, raw: Any) -> None:
        self.is_error = raw.is_error
        self.data = raw.structured_content
        self.text = raw.content[0].text if raw.content else ""


def _call(target: Any, tool: str, **args: Any) -> Result:
    async def run() -> Result:
        async with Client(target) as client:
            return Result(await client.call_tool(tool, args))

    return asyncio.run(run())


def _make_server(
    vault_dir: Path,
    *,
    client: str = "claude-code",
    remote: bool = True,
    db_path: Path | None = None,
) -> Any:
    cfg = Config(
        vault=vault_dir,
        clients={"claude-code": True, "local-agent": False},
        schema=SchemaConfig(
            types=("note", "guide", "decision", "meeting", "reference"),
            statuses=("draft", "active", "done", "archived"),
        ),
        git=GitConfig(auto_commit=False),
    )
    return build_server(
        cfg,
        client=client,
        remote_override=remote,
        db_path=db_path,
        auto_commit=False,
        today=lambda: datetime.date(2026, 4, 20),
    )


def test_list_tools_matches_contract(vault_dir: Path) -> None:
    srv = _make_server(vault_dir)

    async def run() -> list[str]:
        async with Client(srv) as client:
            return [t.name for t in (await client.list_tools()).tools]

    assert asyncio.run(run()) == EXPECTED_TOOLS


def test_mcp_read_find_search_and_privacy(vault_dir: Path) -> None:
    remote_srv = _make_server(vault_dir, client="claude-code", remote=True)
    local_srv = _make_server(vault_dir, client="local-agent", remote=False)

    info = _call(remote_srv, "vault_info").data
    assert info["notes"] == 5
    assert info["remote"] is True
    assert "finance" not in info["tags"]

    found = _call(remote_srv, "find", tag="backend").data
    assert found["total"] == 2

    hits = _call(remote_srv, "search", query="cursor").data
    assert hits["total"] == 1
    assert hits["hits"][0]["note"]["path"] == "meetings/2026-03-10-api-sync.md"

    # Remote client gets the exact same error for missing and private notes.
    hidden = _call(remote_srv, "read", note="personal/salary-notes.md")
    missing = _call(remote_srv, "read", note="personal/missing-note.md")
    assert hidden.is_error is True
    assert missing.is_error is True
    assert hidden.text == "Error executing tool read: Note not found: personal/salary-notes.md"
    assert missing.text == "Error executing tool read: Note not found: personal/missing-note.md"

    # Local client reads the private note cleanly.
    local_read = _call(local_srv, "read", note="personal/salary-notes.md")
    assert local_read.is_error is False
    assert "Compensation" in local_read.data["body"]


def test_mcp_create_update_log_and_error_handling(vault_dir: Path) -> None:
    srv = _make_server(vault_dir, client="claude-code", remote=True)

    created = _call(
        srv,
        "create",
        path="guides/incident-runbook.md",
        title="Incident Runbook",
        type="guide",
        status="active",
        tags=["ops"],
        body="Check service health metrics first.",
    )
    assert created.is_error is False
    v1 = created.data["version"]

    updated = _call(
        srv,
        "update",
        note="guides/incident-runbook.md",
        version=v1,
        append="Escalate to on-call if error rate exceeds 2 percent.",
    )
    assert updated.is_error is False
    v2 = updated.data["version"]
    assert v2 != v1

    # Stale version returns an MCP tool error.
    stale = _call(
        srv,
        "update",
        note="guides/incident-runbook.md",
        version=v1,
        body="Stale",
    )
    assert stale.is_error is True
    assert "Version conflict" in stale.text

    logged = _call(srv, "log", note="guides/incident-runbook.md", entry="Reviewed drill results.")
    assert logged.is_error is False
    note_data = _call(srv, "read", note="guides/incident-runbook.md").data
    assert "- 2026-04-20: Reviewed drill results." in note_data["body"]

    # Path traversal is rejected as a ToolError.
    escape = _call(srv, "read", note="../secret.md")
    assert escape.is_error is True


def test_stdio_transport_roundtrip(vault_dir: Path) -> None:
    env = {**os.environ, "PYTHONPATH": str(PACKAGE_SRC)}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "md_memory", "--vault", str(vault_dir), "--local", "--no-git"],
        env=env,
    )

    async def run() -> dict[str, Any]:
        async with Client(params) as client:
            res = await client.call_tool("vault_info", {})
            assert not res.is_error
            return res.structured_content

    info = asyncio.run(run())
    assert info["notes"] == 7
    assert info["remote"] is False


def test_cli_help_exits_zero() -> None:
    env = {**os.environ, "PYTHONPATH": str(PACKAGE_SRC)}
    proc = subprocess.run(
        [sys.executable, "-m", "md_memory", "--help"],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0
    assert "md-memory" in proc.stdout
    assert "--vault" in proc.stdout


def test_readme_examples_on_example_vault(tmp_path: Path) -> None:
    """Asserts the README example outputs verbatim against examples/vault."""
    example_vault = Path(__file__).resolve().parents[1] / "examples" / "vault"
    srv = _make_server(
        example_vault,
        client="claude-code",
        remote=True,
        db_path=tmp_path / "index.sqlite",
    )

    info = _call(srv, "vault_info").data
    assert info == {
        "vault": "vault",
        "client": "claude-code",
        "remote": True,
        "notes": 3,
        "types": {"decision": 1, "guide": 1, "meeting": 1},
        "tags": ["api", "backend", "caching", "ci", "ops", "redis", "release"],
        "commits": False,
        "problems": [],
    }

    found = _call(srv, "find", tag="backend").data
    assert found["total"] == 2
    assert [n["path"] for n in found["notes"]] == [
        "architecture/cache-layer.md",
        "meetings/2026-03-10-api-sync.md",
    ]

    hits = _call(srv, "search", query="cursor").data
    assert hits["total"] == 1
    assert hits["hits"][0]["note"]["path"] == "meetings/2026-03-10-api-sync.md"
    assert (
        hits["hits"][0]["snippet"]
        == "...e v2 API. ## Action Items - Switch list endpoints to cursor pagination in v2. - Document retry headers in the client SDK guide."
    )

    checklist = _call(srv, "read", note="guides/release-checklist.md").data
    assert checklist["fields"]["type"] == "guide"
    assert checklist["fields"]["tags"] == ["release", "ops", "ci"]
    assert len(checklist["version"]) == 64

    hidden = _call(srv, "read", note="personal/salary-notes.md")
    assert hidden.is_error is True
    assert hidden.text == "Error executing tool read: Note not found: personal/salary-notes.md"
