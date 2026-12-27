"""infra_context: what one service, resource or file is, in a single answer.

The answer fits the caller's token budget. Details go first (properties, then env
values), then the longest lists are shortened from the end; `omitted` says what
was left out. Production resources are listed first so they are the last to go.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from engram.db import redact_properties
from engram.graph import describe_node, get_user_annotations
from engram.redact import redact_value

from .respond import compact_node, compact_resource, fit, shorten, size
from .targets import find, not_found

# Claude Code moves results over 50,000 characters into a file.
MIN_BUDGET, MAX_BUDGET = 150, 12_000
BYTES_PER_TOKEN = 4

_TIER_ORDER = {"red": 0, "orange": 1, "green": 2}
_DEFINES = "('env_var', 'env_def')"
_READS = "('env_ref', 'env_use')"
_DEPENDS = ("DEPENDS_ON", "USES", "MOUNTS", "EXPOSES")
# More rows than any budget can show.
_ROW_LIMIT = 300


def build_infra_context(
    conn: sqlite3.Connection, target: str, token_budget: int = 2000,
) -> dict[str, Any]:
    """Build the structured payload. Returns a dict ready to serialise."""
    match = find(conn, target)
    if not match:
        answer = not_found(conn, target)
        pointer = _other_tool(conn, target)
        if pointer:
            answer.update(message=pointer, hint=pointer)
        return answer

    resources = sorted(match.resources, key=lambda r: (
        _TIER_ORDER.get(r["risk_tier"], 3), r["kind"], r["name"], r["file_path"]))
    files = match.files
    tiers = [r["risk_tier"] for r in resources] or [
        r["risk_tier"] for r in _in_files(conn, "SELECT risk_tier FROM file WHERE path IN ({})", files)]

    omitted: dict[str, int] = {}

    def first(rows: list, name: str) -> list:
        omitted[name] = len(rows) - _ROW_LIMIT
        return rows[:_ROW_LIMIT]

    listed = []
    for r in first(resources, "resources"):
        item = compact_resource(r)
        annotations = get_user_annotations(conn, r["uid"])
        if annotations:
            item["annotations"] = annotations
        properties = {k: v for k, v in redact_properties(r["properties"]).items()
                      if v not in ("", None, [], {})}
        if properties:
            item["properties"] = properties
        listed.append(item)

    payload: dict[str, Any] = {
        "target": target,
        "found": True,
        "summary": {
            "matched_by": match.how,
            "resource_count": len(resources),
            "file_count": len(files),
            "environments": sorted({r["environment"] for r in resources if r["environment"]}),
            "risk_tier": min(tiers, key=lambda t: _TIER_ORDER.get(t, 3), default="green"),
            "formats": sorted({r["kind"].split(":", 1)[0] for r in resources}),
        },
        "resources": listed,
        "dependencies": first(_dependencies(conn, resources), "dependencies"),
        "env_vars": {k: first(v, f"env_vars.{k}") for k, v in _env_vars(conn, files).items()},
        "recent_changes": _recent_changes(conn, files),
    }
    if not resources:
        payload["files"] = first(files, "files")
    budget = max(MIN_BUDGET, min(token_budget, MAX_BUDGET))
    return _compress(payload, budget * BYTES_PER_TOKEN, omitted)


def _other_tool(conn: sqlite3.Connection, target: str) -> str:
    if conn.execute("SELECT 1 FROM technology WHERE name = lower(?)", (target,)).fetchone():
        return (f"'{target}' is a technology, not a resource. "
                f"Call dependents_of(\"{target}\") to see what uses it.")
    if conn.execute(f"SELECT 1 FROM entity WHERE name = ? AND (entity_type IN {_DEFINES} OR "
                    f"entity_type IN {_READS})", (target,)).fetchone():
        return f"'{target}' is an environment variable. Call trace_env_var(\"{target}\")."
    return ""


def _in_files(conn: sqlite3.Connection, sql: str, files: list[str]) -> list[sqlite3.Row]:
    """Run a query with `IN ({})` over many files, below SQLite's parameter limit."""
    rows: list[sqlite3.Row] = []
    for i in range(0, len(files), 500):
        chunk = files[i:i + 500]
        rows += conn.execute(sql.format(",".join("?" * len(chunk))), chunk).fetchall()
    return rows


def _env_vars(conn: sqlite3.Connection, files: list[str]) -> dict[str, Any]:
    """Env vars defined and read in these files, and where else the read ones are defined."""
    inside = set(files)
    defined = _in_files(conn, "SELECT name, value, file_path FROM entity WHERE entity_type IN "
                        f"{_DEFINES} AND file_path IN ({{}}) ORDER BY name", files)
    read = _in_files(conn, "SELECT name, file_path FROM entity WHERE entity_type IN "
                     f"{_READS} AND file_path IN ({{}}) ORDER BY name", files)
    elsewhere = _in_files(conn, "SELECT name, value, file_path FROM entity WHERE entity_type IN "
                          f"{_DEFINES} AND name IN ({{}}) ORDER BY name, file_path",
                          sorted({r["name"] for r in read}))

    def item(r: sqlite3.Row) -> dict[str, Any]:
        value = shorten(redact_value(r["name"], r["value"]), 200)
        return {"name": r["name"], **({"value": value} if value else {}), "file": r["file_path"]}

    return {
        "defined": [item(r) for r in defined],
        "referenced": [{"name": r["name"], "file": r["file_path"]} for r in read],
        "external_definitions": [item(r) for r in elsewhere if r["file_path"] not in inside],
    }


def _dependencies(conn: sqlite3.Connection, resources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What these resources rely on, one hop away."""
    names = {r["uid"]: f"{r['kind']} {r['name']}" for r in resources}
    rows = _in_files(conn, "SELECT src_id, dst_kind, dst_id, rel_type FROM edge WHERE "
                     "src_kind = 'resource' AND src_id IN ({}) AND rel_type IN "
                     f"{_DEPENDS} ORDER BY rel_type, dst_kind", list(names))
    seen, out = set(), []
    for r in rows:
        key = (names[r["src_id"]], r["dst_kind"], r["dst_id"], r["rel_type"])
        if key in seen:
            continue
        seen.add(key)
        out.append(compact_node(describe_node(conn, r["dst_kind"], r["dst_id"]),
                                rel_type=r["rel_type"],
                                needed_by=names[r["src_id"]] if len(names) > 1 else None))
    return out


def _recent_changes(conn: sqlite3.Connection, files: list[str]) -> list[dict[str, Any]]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    rows = [r for r in _in_files(conn, "SELECT path, modified_at FROM file WHERE path IN ({})", files)
            if r["modified_at"] >= cutoff]
    rows.sort(key=lambda r: r["modified_at"], reverse=True)
    return [{"file": r["path"], "modified_at": r["modified_at"]} for r in rows[:50]]


def _compress(payload: dict[str, Any], limit: int, omitted: dict[str, int]) -> dict[str, Any]:
    trimmed = []
    if size(payload) > limit:
        for r in payload["resources"]:
            r.pop("properties", None)
        trimmed.append("properties")
    if size(payload) > limit:
        for key in ("defined", "external_definitions"):
            for entry in payload["env_vars"][key]:
                entry.pop("value", None)
        trimmed.append("env values")
    if trimmed:
        payload["_compression"] = trimmed
    payload = fit(payload, limit, omitted)
    if size(payload) > limit:  # only a very long target gets here
        payload["target"] = shorten(payload["target"], 60)
        payload = {k: payload[k] for k in ("target", "found", "summary")}
    return payload
