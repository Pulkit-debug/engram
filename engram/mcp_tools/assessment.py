"""blast_radius: run the safety assessment and shape it for an agent."""

from __future__ import annotations

import sqlite3
from typing import Any

from engram.redact import redact_text
from engram.safety.blast_radius import assess, assess_command

from .respond import compact_node, compact_resource, fit, shorten


def build_assessment(
    conn: sqlite3.Connection | None, operation: str, target: str, *,
    cwd: str = "", namespace: str = "", graph_problem: str = "",
) -> dict[str, Any]:
    """`conn` is None when there is no usable graph; `graph_problem` then says why."""
    if target or namespace:
        result = assess(conn, operation, target, namespace=namespace, cwd=cwd)
    else:
        result = assess_command(conn, operation, cwd=cwd)
    if result is None:
        return {
            "action": "proceed", "risk_tier": "green", "operation": shorten(operation, 300),
            "reasons": ["Nothing in this command is an infrastructure operation Engram recognises."],
        }

    action, tier = result.action, result.risk_tier
    if graph_problem and action == "proceed" and result.operation_class != "read":
        action, tier = "confirm", "orange"
    payload: dict[str, Any] = {
        "action": action,
        "risk_tier": tier,
        "environment": result.environment or "unknown",
        "reasons": [shorten(r, 500) for r in result.reasons],
        "operation": shorten(result.operation, 300),
        "operation_class": result.operation_class,
        "target": shorten(result.target, 300),
        "matched_by": result.matched_by,
        "namespace": result.namespace,
        "resource_count": len(result.resolved_resources),
        "dependent_count": len(result.dependents),
        "dependents": [compact_node(d, rel_type=d.get("rel_type")) for d in result.dependents],
        "resolved_resources": [compact_resource(r) for r in result.resolved_resources],
        "incident_refs": [{**ref, "content": shorten(redact_text(ref["content"]), 500)}
                          for ref in result.incident_refs],
    }
    if graph_problem:
        payload["warning"] = (f"Assessed from names and paths only, so dependents are unknown. "
                              f"{graph_problem}")
    elif not (cwd or result.resolved_resources) and result.operation_class != "read":
        payload["hint"] = ("Nothing in the index matched. If the command acts on its directory or "
                           "on a relative path, call again with `cwd`.")
    return fit({k: v for k, v in payload.items() if v != ""})
