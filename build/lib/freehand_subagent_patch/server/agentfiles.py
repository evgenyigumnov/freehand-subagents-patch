"""Load named subagent definitions from project and user Markdown files (standard library only)."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_FIELDS = {"name", "description", "model", "reasoning_effort", "max_concurrent"}
_BLOCK_STYLE = re.compile(r"^[|>][+-]?$")


@dataclass(frozen=True)
class AgentDefinition:
    name: str
    description: str
    model: str | None
    reasoning_effort: str | None
    max_concurrent: int | None
    instructions: str
    locked_fields: frozenset[str]
    path: Path


def _unquoted_comment(value: str) -> str:
    quote = None
    escaped = False
    for index, char in enumerate(value):
        if escaped:
            escaped = False
        elif char == "\\" and quote == '"':
            escaped = True
        elif quote and char == quote:
            quote = None
        elif not quote and char in "\"'":
            quote = char
        elif not quote and char == "#" and (index == 0 or value[index - 1].isspace()):
            return value[:index].rstrip()
    return value.strip()


def _scalar(raw: str) -> Any:
    value = raw.strip()
    if not value:
        return ""
    if value.startswith('"'):
        try:
            parsed = json.loads(value)
        except ValueError as exc:
            raise ValueError("invalid quoted YAML scalar") from exc
        if not isinstance(parsed, str):
            raise ValueError("front matter values must be scalars")
        return parsed
    if value.startswith("'"):
        if len(value) < 2 or not value.endswith("'"):
            raise ValueError("invalid quoted YAML scalar")
        return value[1:-1].replace("''", "'")
    value = _unquoted_comment(value)
    if value in ("~", "null", "Null", "NULL"):
        return None
    if value.lower() in ("true", "false"):
        return value.lower() == "true"
    return value


def _line_body(line: str) -> str:
    return line[:-2] if line.endswith("\r\n") else line[:-1] if line.endswith(("\n", "\r")) else line


def _fold_block(value: str) -> str:
    """Fold ordinary line breaks to spaces while preserving paragraph breaks and final newlines."""
    trailing = len(value) - len(value.rstrip("\n"))
    content = value[:-trailing] if trailing else value
    if not content:
        return "\n" * trailing
    output: list[str] = []
    blank_lines = 0
    has_content = False
    for line in content.split("\n"):
        if not line:
            blank_lines += 1
            continue
        if has_content:
            output.append("\n" * (blank_lines + 1) if blank_lines else " ")
        elif blank_lines:
            output.append("\n" * blank_lines)
        output.append(line)
        has_content = True
        blank_lines = 0
    output.append("\n" * trailing)
    return "".join(output)


def _block_scalar(lines: list[str], start: int, parent_indent: int, style: str) -> tuple[str, int]:
    """Read an indented literal/folded YAML block and return its value and the next front-matter line."""
    indent = None
    for index in range(start, len(lines)):
        body = _line_body(lines[index])
        if not body.strip():
            continue
        candidate = len(body) - len(body.lstrip(" "))
        if candidate <= parent_indent:
            return "", start
        indent = candidate
        break
    if indent is None:
        return "", len(lines)

    pieces: list[str] = []
    index = start
    while index < len(lines):
        source = lines[index]
        body = _line_body(source)
        if body.strip():
            leading = len(body) - len(body.lstrip(" "))
            if leading < indent:
                break
            body = body[indent:]
        else:
            body = ""
        pieces.append(body)
        if source.endswith(("\n", "\r")):
            pieces.append("\n")
        index += 1

    value = "".join(pieces)
    if style.startswith(">"):
        value = _fold_block(value)
    chomp = style[1:]
    if chomp == "-":
        value = value.rstrip("\n")
    elif chomp != "+" and value.endswith("\n"):
        value = value.rstrip("\n") + "\n"
    return value, index


def parse_agent_file(path: Path, requested_name: str) -> AgentDefinition:
    """Parse the scalar YAML front matter and Markdown instructions from one agent file."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"cannot read agent definition {path}: {exc}") from None
    lines = text.splitlines(keepends=True)
    if not lines or _line_body(lines[0]).strip() != "---":
        raise ValueError(f"{path} must start with YAML front matter (---)")
    try:
        end = next(index for index in range(1, len(lines)) if _line_body(lines[index]).strip() == "---")
    except StopIteration:
        raise ValueError(f"{path} has no closing YAML front matter delimiter") from None

    values: dict[str, Any] = {}
    index = 1
    while index < end:
        line_number = index + 1
        line = _line_body(lines[index])
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        if ":" not in line:
            raise ValueError(f"{path}:{line_number}: expected a YAML key: value")
        key, raw = line.split(":", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"{path}:{line_number}: invalid front matter key")
        if key in values:
            raise ValueError(f"{path}:{line_number}: duplicate front matter field {key!r}")
        if key in _FIELDS:
            block_style = raw.strip()
            if _BLOCK_STYLE.fullmatch(block_style):
                parent_indent = len(line) - len(line.lstrip(" "))
                values[key], index = _block_scalar(lines, index + 1, parent_indent, block_style)
                continue
            try:
                values[key] = _scalar(raw)
            except ValueError as exc:
                raise ValueError(f"{path}:{line_number}: {exc}") from None
        index += 1

    declared_name = values.get("name") or requested_name
    if not isinstance(declared_name, str) or declared_name != requested_name:
        raise ValueError(f"{path}: front matter name must match requested agent {requested_name!r}")

    strings: dict[str, str | None] = {}
    for field in ("description", "model", "reasoning_effort"):
        value = values.get(field)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{path}: front matter {field} must be a string")
        if isinstance(value, str):
            normalized = value if field == "description" else value.strip()
            strings[field] = normalized if normalized else None
        else:
            strings[field] = None

    raw_concurrency = values.get("max_concurrent")
    if raw_concurrency is None:
        concurrency = None
    elif isinstance(raw_concurrency, bool):
        raise ValueError(f"{path}: front matter max_concurrent must be a positive integer")
    else:
        try:
            concurrency = int(raw_concurrency)
        except (TypeError, ValueError):
            raise ValueError(f"{path}: front matter max_concurrent must be a positive integer") from None
        if concurrency < 1:
            raise ValueError(f"{path}: front matter max_concurrent must be a positive integer")

    locked_fields = frozenset(
        field for field in ("model", "reasoning_effort", "max_concurrent")
        if values.get(field) not in (None, "")
    )
    return AgentDefinition(
        name=declared_name,
        description=strings["description"] if strings["description"] is not None else "",
        model=strings["model"],
        reasoning_effort=strings["reasoning_effort"],
        max_concurrent=concurrency,
        instructions="".join(lines[end + 1:]).strip(),
        locked_fields=locked_fields,
        path=path,
    )


def load_agent_definition(name: str, workdir: Path, home: Path | None = None) -> AgentDefinition | None:
    """Resolve `<workdir>/.freehand/agents` before `$FREEHAND_HOME/agents` for a named role."""
    if not isinstance(name, str) or not _NAME.fullmatch(name) or name in (".", ".."):
        raise ValueError("agent name must contain only letters, numbers, '.', '_' or '-'")
    home = home or Path(os.environ.get("FREEHAND_HOME") or (Path.home() / ".freehand"))
    candidates = (Path(workdir) / ".freehand" / "agents" / (name + ".md"), Path(home) / "agents" / (name + ".md"))
    for path in candidates:
        if path.is_file():
            return parse_agent_file(path, name)
    return None
