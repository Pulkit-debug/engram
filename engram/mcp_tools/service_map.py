"""service_map: which services depend on which, across formats.

A "service" is a name. Resources that share it (a Deployment, a Service, a
Dockerfile) are one node, and an edge means some resource of one depends on
some resource of the other. The result is an adjacency list plus Mermaid source.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from .respond import MAX_BYTES, size
from .targets import find, not_found

MAX_NODES = 60
_TIER_ORDER = {"red": 0, "orange": 1, "green": 2}


def build_service_map(conn: sqlite3.Connection, scope: str = "all") -> dict[str, Any]:
    """Build the map for 'all', or for one service and its direct neighbours."""
    scope = scope or "all"
    nodes: dict[str, dict[str, Any]] = {}
    uid_to_name: dict[str, str] = {}
    for r in conn.execute("SELECT uid, name, kind, environment, risk_tier FROM resource "
                          "WHERE name <> ''"):
        uid_to_name[r["uid"]] = r["name"]
        n = nodes.setdefault(r["name"], {"formats": set(), "environments": set(),
                                         "risk_tier": "green", "resource_count": 0})
        n["formats"].add(r["kind"].split(":", 1)[0])
        if r["environment"]:
            n["environments"].add(r["environment"])
        n["risk_tier"] = min(n["risk_tier"], r["risk_tier"], key=lambda t: _TIER_ORDER.get(t, 3))
        n["resource_count"] += 1

    roots: set[str] = set()
    if scope != "all":
        roots = {scope} if scope in nodes else {
            r["name"] for r in find(conn, scope).resources if r["name"]}
        if not roots:
            return not_found(conn, scope, "service", scope=scope)

    edges: set[tuple[str, str]] = set()
    for e in conn.execute("SELECT src_id, dst_id FROM edge WHERE src_kind = 'resource' AND "
                          "dst_kind = 'resource' AND rel_type IN ('DEPENDS_ON', 'USES')"):
        # An edge to something not indexed holds its name instead of a uid.
        src, dst = uid_to_name.get(e["src_id"]), uid_to_name.get(e["dst_id"], e["dst_id"])
        if src and dst and src != dst and (not roots or src in roots or dst in roots):
            edges.add((src, dst))

    degree: dict[str, int] = {name: 0 for name in roots}
    for edge in edges:
        for name in edge:
            degree[name] = degree.get(name, 0) + 1
    ranked = sorted(degree, key=lambda n: (
        n not in roots, _TIER_ORDER.get(nodes.get(n, {}).get("risk_tier", ""), 3), -degree[n], n))

    shown = min(len(ranked), MAX_NODES)
    while True:
        payload = _render(scope, ranked[:shown], nodes, edges)
        if size(payload) <= MAX_BYTES or shown <= 1:
            break
        shown = shown * 3 // 4
    if shown < len(ranked):
        payload["omitted"] = {"nodes": len(ranked) - shown,
                              "edges": len(edges) - payload["edge_count"]}
        payload["hint"] = "Production and well-connected services are shown. " \
                          "Pass one service name as `scope` to see all of its neighbours."
    if not roots:
        alone = len(nodes) - len(degree.keys() & nodes.keys())
        if alone:
            payload["unconnected_count"] = alone
            payload["note"] = (f"{alone} indexed name(s) have no declared dependency in either "
                               "direction and are not on the map.")
    return payload


def _render(scope: str, names: list[str], nodes: dict[str, dict[str, Any]],
            edges: set[tuple[str, str]]) -> dict[str, Any]:
    kept = set(names)
    adjacency: dict[str, list[str]] = {}
    for src, dst in sorted(edges):
        if src in kept and dst in kept:
            adjacency.setdefault(src, []).append(dst)
    meta = {}
    for name in names:
        n = nodes.get(name)
        meta[name] = {"indexed": False} if n is None else {
            "formats": sorted(n["formats"]), "environments": sorted(n["environments"]),
            "risk_tier": n["risk_tier"], "resource_count": n["resource_count"]}
    return {
        "scope": scope,
        "found": True,
        "node_count": len(meta),
        "edge_count": sum(map(len, adjacency.values())),
        "nodes": meta,
        "adjacency": adjacency,
        "mermaid": _mermaid(names, meta, adjacency),
    }


def _label(text: str) -> str:
    """Escape a Mermaid label. '#' starts an entity code there, so it goes first."""
    for char, code in (("#", "#35;"), ("&", "#amp;"), ('"', "#quot;"), ("<", "#lt;"),
                       (">", "#gt;"), ("`", "#96;")):
        text = text.replace(char, code)
    return " ".join(text.split())


def _mermaid(names: list[str], meta: dict[str, dict[str, Any]],
             adjacency: dict[str, list[str]]) -> str:
    ids: dict[str, str] = {}
    taken: set[str] = set()
    for name in names:
        base = node_id = "n_" + re.sub(r"[^A-Za-z0-9]+", "_", name)
        n = 1
        while node_id in taken:  # "a-b" and "a_b"
            n += 1
            node_id = f"{base}_{n}"
        taken.add(node_id)
        ids[name] = node_id
    lines = ["graph LR",
             "    classDef red fill:#ffd5d5,stroke:#c0392b,color:#000",
             "    classDef orange fill:#ffe7b3,stroke:#d68910,color:#000",
             "    classDef green fill:#d5f5dd,stroke:#27ae60,color:#000"]
    for name in names:
        envs = ", ".join(meta[name].get("environments", ()))
        label = _label(name) + (f"<br/><small>{_label(envs)}</small>" if envs else "")
        tier = meta[name].get("risk_tier")
        lines.append(f'    {ids[name]}["{label}"]' + (f":::{tier}" if tier else ""))
    for src, dsts in adjacency.items():
        lines += [f"    {ids[src]} --> {ids[dst]}" for dst in dsts]
    return "\n".join(lines)
