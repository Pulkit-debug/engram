"""dependents_of: everything in the graph that points at a target."""

from __future__ import annotations

import sqlite3
from typing import Any

from engram.graph import describe_node
from engram.safety.blast_radius import collect_dependents

from .respond import compact_node, compact_resource, fit
from .targets import find, not_found

_ENV_TYPES = "('env_var', 'env_def', 'env_ref', 'env_use')"
_TIER_ORDER = {"red": 0, "orange": 1, "green": 2}
# Enough to count honestly; the response shows as many as fit.
_LIMIT = 2000


def build_dependents(conn: sqlite3.Connection, target: str) -> dict[str, Any]:
    match = find(conn, target)
    technology = conn.execute("SELECT name FROM technology WHERE name = lower(?)",
                              (target,)).fetchone()
    variables = conn.execute(f"SELECT uid, file_path, entity_type FROM entity WHERE name = ? AND "
                             f"entity_type IN {_ENV_TYPES}",
                             (target.removeprefix("$").strip("{}"),)).fetchall()
    if not (match or technology or variables):
        return not_found(conn, target, "resource, service, technology, env var or file")

    found: dict[tuple[str, str], dict[str, Any]] = {}
    # What was asked about does not depend on itself, and neither does the rest of a named file.
    own = {("resource", r["uid"]) for r in match.resources}
    by_path = "path" in match.how
    if by_path:
        own |= {("file", f) for f in match.files}

    def collect(kind: str, ident: str, via: str = "") -> list[tuple[str, str]]:
        new = []
        for dep in collect_dependents(conn, kind, ident, hops=1, limit=_LIMIT):
            key = (dep["kind"], dep["id"])
            if key in own or key in found or len(found) >= _LIMIT:
                continue
            node = describe_node(conn, *key)
            if by_path and node.get("file_path") in match.files:
                continue
            found[key] = compact_node(node, rel_type=dep["rel_type"], via=via)
            new.append(key)
        return new

    for r in match.resources:
        collect("resource", r["uid"])
    for name in sorted({r["name"] for r in match.resources}):
        collect("resource", name)  # an edge to something not indexed yet holds its name
    if by_path:
        for f in match.files:
            for e in conn.execute(f"SELECT uid, name FROM entity WHERE file_path = ? AND "
                                  f"entity_type IN {_ENV_TYPES}", (f,)).fetchall():
                collect("entity", e["uid"], via=f"env var {e['name']}")
    if technology:
        for kind, ident in collect("technology", technology["name"]):
            if kind == "resource":
                user = found[(kind, ident)]
                collect("resource", ident, via=f"{user['kind']} {user['name']}")
    for v in variables:
        collect("entity", v["uid"])
        key = ("file", v["file_path"])
        if v["entity_type"] in ("env_ref", "env_use") and key not in found:
            found[key] = compact_node(describe_node(conn, *key), rel_type="USES_ENV")

    dependents = sorted(found.values(), key=lambda d: (
        _TIER_ORDER.get(d.get("risk_tier", ""), 3), d["kind"], d["name"]))
    how = [match.how] if match else []
    how += ["technology"] if technology else []
    how += ["env var"] if variables else []
    payload: dict[str, Any] = {
        "target": target,
        "found": True,
        "matched_by": ", ".join(how),
        "matched": [compact_resource(r) for r in match.resources[:10]],
        "dependent_count": len(dependents),
        "dependents": dependents,
    }
    if len(match.resources) > 10:
        payload["matched_count"] = len(match.resources)
    if not dependents:
        payload["note"] = ("No indexed file declares a dependency on this. Something undeclared, "
                           "or in a repo that is not indexed, may still use it.")
    return fit(payload)
