"""Privacy evaluation and client visibility filtering."""

from __future__ import annotations

from typing import Any

PUBLIC = "public"
PRIVATE = "private"
VALID_PRIVACY = frozenset({PUBLIC, PRIVATE})


def effective_privacy(
    fields: dict[str, Any],
    *,
    header_broken: bool = False,
    default_privacy: str = PUBLIC,
) -> str:
    """Computes fail-closed note privacy from frontmatter fields.

    Broken frontmatter or unrecognized values always default to 'private' so
    a malformed header never leaks a note to a remote client.
    """
    if header_broken:
        return PRIVATE
    raw = fields.get("privacy")
    if raw is None or raw == "":
        return default_privacy if default_privacy in VALID_PRIVACY else PRIVATE
    if raw in VALID_PRIVACY:
        return str(raw)
    return PRIVATE


def is_visible(privacy_value: str, *, client_is_remote: bool) -> bool:
    """Returns True if a note with the given privacy is visible to the client."""
    if not client_is_remote:
        return True
    return privacy_value == PUBLIC
