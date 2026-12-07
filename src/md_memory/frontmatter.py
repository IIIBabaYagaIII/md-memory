"""YAML frontmatter parser and serializer for Markdown notes."""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass
from typing import Any

import yaml


class FrontmatterError(ValueError):
    """Frontmatter exists but cannot be parsed safely."""


@dataclass(frozen=True)
class Parsed:
    fields: dict[str, Any]
    body: str
    has_frontmatter: bool


@dataclass(frozen=True)
class Split:
    raw: str | None
    body: str


def split(text: str) -> Split:
    """Separates YAML frontmatter from the Markdown body without parsing YAML."""
    normalized = text.removeprefix("\ufeff").replace("\r\n", "\n")
    lines = normalized.split("\n")
    if lines[0].rstrip() != "---":
        return Split(raw=None, body=normalized)
    for i in range(1, len(lines)):
        if lines[i].rstrip() in ("---", "..."):
            return Split(raw="\n".join(lines[1:i]), body="\n".join(lines[i + 1 :]))
    raise FrontmatterError("Unclosed YAML frontmatter: missing closing '---'")


def parse(text: str) -> Parsed:
    """Parses frontmatter and body into a structured result."""
    parts = split(text)
    if parts.raw is None:
        return Parsed(fields={}, body=parts.body, has_frontmatter=False)
    data = _load_yaml(parts.raw)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise FrontmatterError("Frontmatter must be a YAML mapping of key: value pairs")
    return Parsed(
        fields={str(key): _plain(value) for key, value in data.items()},
        body=parts.body,
        has_frontmatter=True,
    )


def compose(raw: str, body: str) -> str:
    """Combines raw YAML frontmatter and Markdown body into a note string."""
    return f"---\n{raw.rstrip(chr(10))}\n---\n{body}"


def dump(fields: dict[str, Any]) -> str:
    """Serializes frontmatter fields in clean Obsidian-compatible YAML."""
    prepared = {key: _date_or_value(value) for key, value in fields.items()}
    return yaml.dump(
        prepared,
        Dumper=_Dumper,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=10_000,
    )


def set_line(raw: str, key: str, value: str) -> str:
    """Updates or appends a single scalar line in raw frontmatter without disturbing other lines."""
    pattern = re.compile(rf"^{re.escape(key)}:.*$", re.MULTILINE)
    if pattern.search(raw):
        return pattern.sub(lambda _: f"{key}: {value}", raw, count=1)
    stripped = raw.rstrip("\n")
    return f"{stripped}\n{key}: {value}" if stripped else f"{key}: {value}"


def _load_yaml(raw: str) -> Any:
    try:
        for event in yaml.parse(raw, Loader=yaml.SafeLoader):
            if isinstance(event, yaml.AliasEvent):
                raise FrontmatterError("YAML aliases are not supported in frontmatter")
        root = yaml.compose(raw, Loader=yaml.SafeLoader)
        if isinstance(root, yaml.MappingNode):
            seen: set[str] = set()
            for key_node, _value_node in root.value:
                if isinstance(key_node, yaml.ScalarNode):
                    key = key_node.value
                    if key in seen:
                        raise FrontmatterError(f"Duplicate key '{key}' in frontmatter")
                    seen.add(key)
        return yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise FrontmatterError(" ".join(str(exc).split())) from exc


def _plain(value: Any) -> Any:
    """Converts YAML scalar types (such as dates) into JSON-safe Python primitives."""
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value.isoformat()
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    return value


_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _date_or_value(value: Any) -> Any:
    if isinstance(value, str) and _ISO_DATE.match(value):
        try:
            return datetime.date.fromisoformat(value)
        except ValueError:
            return value
    return value


class _Emitter(yaml.emitter.Emitter):
    def choose_scalar_style(self) -> str:
        style = super().choose_scalar_style()
        return '"' if style == "'" else style


class _Dumper(_Emitter, yaml.serializer.Serializer, yaml.representer.SafeRepresenter, yaml.resolver.Resolver):
    def __init__(self, stream: Any, **kwargs: Any) -> None:
        yaml.SafeDumper.__init__(self, stream, **kwargs)


_Dumper.add_representer(
    type(None), lambda dumper, _: dumper.represent_scalar("tag:yaml.org,2002:null", "")
)


def _represent_list(dumper: yaml.SafeDumper, items: list[Any]) -> yaml.Node:
    simple = all(not isinstance(item, (list, dict)) for item in items)
    return dumper.represent_sequence("tag:yaml.org,2002:seq", items, flow_style=simple)


_Dumper.add_representer(list, _represent_list)
