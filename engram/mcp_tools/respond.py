"""Shaping what the tools return: small, valid, and useful to an agent on its own."""

from __future__ import annotations

import json
from typing import Any

# About 5k tokens. Claude Code warns at 10k, and an agent has other things to read.
MAX_BYTES = 20_000


class ToolProblem(Exception):
    """An answer that is not a result: what went wrong, and what the agent should do next."""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.payload = {"error": code, "message": message, **extra}


def dump(payload: Any) -> str:
    """Compact JSON. Unpaired surrogates would break the UTF-8 stream, so they become '?'."""
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return text.encode("utf-8", "replace").decode("utf-8")


def size(payload: Any) -> int:
    return len(dump(payload).encode("utf-8"))


def clean(text: str, name: str, *, limit: int = 1000) -> str:
    """Normalise a string argument, or say why it cannot be used."""
    text = text.encode("utf-8", "replace").decode("utf-8").replace("\0", "").strip()
    if len(text) > limit:
        raise ToolProblem("bad_arguments",
                          f"{name} is {len(text)} characters long; the limit is {limit}.")
    return text


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def compact_node(node: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """graph.describe_node without its duplicate fields, and without empty ones."""
    kind = node.get("resource_kind") or node.get("entity_type") or node["kind"]
    name = node["name"]
    if kind == "file":
        name = name.replace("\\", "/").rsplit("/", 1)[-1]
    out = {"kind": kind, "name": name, "namespace": node.get("namespace"),
           "environment": node.get("environment"), "risk_tier": node.get("risk_tier"),
           "file": node.get("file_path"), **extra}
    return {k: v for k, v in out.items() if v not in (None, "")}


def compact_resource(row: dict[str, Any]) -> dict[str, Any]:
    return compact_node({**row, "resource_kind": row["kind"]})


def fit(payload: dict[str, Any], limit: int = MAX_BYTES,
        omitted: dict[str, int] | None = None) -> dict[str, Any]:
    """Shorten the biggest lists until the payload fits. `omitted` says what was cut.

    Lists are cut from the end, so callers put what matters most first. Pass in
    `omitted` what the caller already left out.
    """
    omitted = {k: v for k, v in (omitted or {}).items() if v > 0}
    if omitted:
        payload["omitted"] = omitted
    while size(payload) > limit:
        lists = [(size(v), path, v) for path, v in _lists(payload)]
        if not lists:
            break
        _, path, biggest = max(lists, key=lambda x: x[0])
        cut = max(1, len(biggest) // 4)
        del biggest[-cut:]
        omitted[path] = omitted.get(path, 0) + cut
        payload["omitted"] = omitted
    return payload


def _lists(payload: dict[str, Any], prefix: str = ""):
    for key, value in payload.items():
        if key == "omitted":
            continue
        if isinstance(value, list) and value:
            yield prefix + key, value
        elif isinstance(value, dict):
            yield from _lists(value, f"{prefix}{key}.")
