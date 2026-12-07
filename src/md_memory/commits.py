"""Optional per-write git commits attributed to the calling client."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

log = logging.getLogger("md_memory")

_COMMITTER = {
    "GIT_COMMITTER_NAME": "md-memory",
    "GIT_COMMITTER_EMAIL": "md-memory@localhost",
}
_GIT_OPTIONS = ["-c", "commit.gpgsign=false", "-c", "core.quotepath=off"]
_REPO_OVERRIDES = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"}
_RETRIES = 3
_REASON_MAX = 160
_SAFE_AUTHOR = re.compile(r"[^A-Za-z0-9._ -]+")


def _sanitize_author(author: str) -> str:
    cleaned = _SAFE_AUTHOR.sub("", author).strip()
    return cleaned or "md-memory"


def _sanitize_email_local(author: str) -> str:
    local = re.sub(r"[^A-Za-z0-9._-]+", "-", author.lower()).strip("-")
    return local or "md-memory"


def _short_reason(stderr: str, fallback: str) -> str:
    lines = [ln.strip() for ln in stderr.splitlines() if ln.strip().startswith(("fatal:", "error:"))]
    text = " ".join(lines) or " ".join(fallback.split()) or "git command failed"
    if len(text) <= _REASON_MAX:
        return text
    return text[: _REASON_MAX - 1].rstrip() + "..."


class Committer:
    """Commits individual note writes to git when the vault is its own repository."""

    def __init__(self, root: Path, *, enabled: bool = True, git: str = "git") -> None:
        self.root = root.resolve()
        self.git = shutil.which(git) if enabled else None
        self.last_error: str | None = None
        self.enabled = bool(enabled and self.git is not None and self._own_repo())
        if enabled and not self.enabled:
            log.info("Vault %s is not a git repository root or git is unavailable; auto-commit disabled", self.root)

    def _own_repo(self) -> bool:
        try:
            top = self._run(["rev-parse", "--show-toplevel"]).strip()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            return False
        return Path(top).resolve() == self.root

    def commit(self, rel_path: str, author: str, message: str) -> str | None:
        """Stages and commits a single file. Returns the short commit hash or None."""
        self.last_error = None
        if not self.enabled:
            return None
        safe_author = _sanitize_author(author)
        email = f"{_sanitize_email_local(author)}@md-memory.localhost"
        steps = (
            ["add", "--", rel_path],
            [
                "commit",
                "--only",
                "--quiet",
                f"--author={safe_author} <{email}>",
                "-m",
                message,
                "--",
                rel_path,
            ],
        )
        try:
            for step in steps:
                self._run(step)
            return self._run(["rev-parse", "--short", "HEAD"]).strip()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
            stderr = getattr(exc, "stderr", "") or ""
            detail = stderr or str(exc)
            log.warning("Failed to commit %s: %s", rel_path, " ".join(detail.split()))
            self.last_error = _short_reason(stderr, detail)
            return None

    def _run(self, args: list[str]) -> str:
        assert self.git is not None
        env = {
            **{k: v for k, v in os.environ.items() if k not in _REPO_OVERRIDES},
            **_COMMITTER,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CEILING_DIRECTORIES": str(self.root.parent),
        }
        for attempt in range(_RETRIES):
            proc = subprocess.run(
                [self.git, *_GIT_OPTIONS, *args],
                cwd=self.root,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                stdin=subprocess.DEVNULL,
            )
            if proc.returncode == 0:
                return proc.stdout
            if "index.lock" in proc.stderr and attempt < _RETRIES - 1:
                time.sleep(0.3 * (attempt + 1))
                continue
            raise subprocess.CalledProcessError(proc.returncode, args, proc.stdout, proc.stderr)
        raise AssertionError("unreachable")
