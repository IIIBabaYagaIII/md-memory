# md-memory

An MCP (Model Context Protocol) server that gives AI agents persistent long-term memory stored in a plain folder of Markdown notes with YAML frontmatter (Obsidian-compatible).

## What It Solves

- **Plain-text ownership:** Every memory lives as a readable `.md` file in your vault — no proprietary database lock-in.
- **Safe concurrent writes:** Optimistic concurrency via SHA-256 content hashes (`version`), atomic temp-file replacement, and OS byte-range locking protect notes against race conditions.
- **Client privacy boundaries:** Notes marked `privacy: private` are invisible to remote clients (returning the exact same `Note not found` response as nonexistent paths).
- **Optional audit trail:** Every write can be committed to the vault's git repository under the calling client's author name.

## Architecture

```mermaid
flowchart LR
    C["AI Client (Claude Desktop / Claude Code / Local Agent)"] -->|MCP stdio JSON-RPC| S["md-memory Server"]
    S --> P["Privacy Filter (remote vs local)"]
    P --> I["SQLite + FTS5 Cache (.md-memory/index.sqlite)"]
    P --> W["Atomic Writer + File Lock"]
    W --> V["Markdown Vault (.md + YAML frontmatter)"]
    W -->|optional| G["Git Auto-Commit (per-write)"]
```

## Installation

Requires Python 3.11 or newer.

```bash
pip install .
```

Or run directly from a checkout with `uv`:

```bash
uv run md-memory --help
```

## Configuration

Copy `config.example.yaml` and point `vault` to your Markdown folder:

```yaml
vault: /path/to/vault

clients:
  claude-desktop:
    remote: true
  claude-code:
    remote: true
  local-agent:
    remote: false

default_remote: true

schema:
  fields: [type, status, tags, privacy, created, updated]
  types: [note, guide, decision, meeting, reference]
  statuses: [draft, active, done, archived]
  default_privacy: public

git:
  auto_commit: true

log_section: Log
```

### CLI Options

- `--vault PATH` (or `MD_MEMORY_VAULT`): path to the Markdown vault directory.
- `--config PATH` (or `MD_MEMORY_CONFIG`): path to a YAML configuration file.
- `--client NAME`: client name for privacy lookup and git commit author (default: `mcp-client`).
- `--remote` / `--local`: override client remoteness for this process.
- `--no-git`: disable automatic git commits for this session.

### Claude Desktop Setup

Add to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "md-memory": {
      "command": "uv",
      "args": [
        "run",
        "--directory",
        "/path/to/md-memory",
        "md-memory",
        "--vault",
        "/path/to/vault",
        "--client",
        "claude-desktop",
        "--remote"
      ]
    }
  }
}
```

### Claude Code Setup

Register the stdio server in Claude Code:

```bash
claude mcp add md-memory -- uv run --directory /path/to/md-memory md-memory --vault /path/to/vault --client claude-code --remote
```

## Tools

| Tool | Purpose |
|------|---------|
| `vault_info` | Summary counts, visible tags, git commit status, and visible frontmatter issues |
| `read` | Read a note by relative path or stem name, returning frontmatter, body, and `version` hash |
| `find` | Query notes by `type`, `status`, `tag`, `folder`, or arbitrary frontmatter `field`/`value` |
| `search` | Full-text SQLite FTS5 keyword search across note names, tags, and bodies |
| `create` | Atomically create a new note with YAML frontmatter (`created` / `updated` set automatically) |
| `update` | Update frontmatter fields and/or body (`replace` or `append`) using `version` for conflict detection |
| `log` | Append a dated single-line bullet entry under a Markdown section (default: `## Log`) |

## Verified Examples on `examples/vault`

The outputs below are asserted against `examples/vault` in `tests/test_server.py` for a remote `claude-code` client (`--remote` hides `personal/salary-notes.md` because it has `privacy: private`):

- `vault_info()`:

```json
{
  "vault": "vault",
  "client": "claude-code",
  "remote": true,
  "notes": 3,
  "types": {
    "decision": 1,
    "guide": 1,
    "meeting": 1
  },
  "tags": [
    "api",
    "backend",
    "caching",
    "ci",
    "ops",
    "redis",
    "release"
  ],
  "commits": false,
  "problems": []
}
```

- `find(tag="backend")` returns `total: 2` (`architecture/cache-layer.md` and `meetings/2026-03-10-api-sync.md`).
- `search(query="cursor")` returns `total: 1` matching `meetings/2026-03-10-api-sync.md` with snippet:
  `"...e v2 API. ## Action Items - Switch list endpoints to cursor pagination in v2. - Document retry headers in the client SDK guide."`
- `read(note="guides/release-checklist.md")` returns `fields.type == "guide"`, `fields.tags == ["release", "ops", "ci"]`, and its 64-char SHA-256 `version`.
- `read(note="personal/salary-notes.md")` as a remote client fails with:
  `Error executing tool read: Note not found: personal/salary-notes.md`

## Limitations

- **No delete or rename tools:** Removing or moving notes is left to the user or git.
- **Keyword search only:** Uses SQLite FTS5 (`unicode61` tokenizer), not vector embeddings.
- **Single-host locking:** File locking (`msvcrt` / `fcntl`) coordinates concurrent writers on one machine, not across network filesystems.
- **Flat path safety:** Symlinks inside the vault and paths escaping the vault root are always rejected.

## Tests

All tests run on temporary synthetic vaults in `tmp_path`:

```bash
uv run pytest
```

## License

MIT — see [LICENSE](LICENSE).
