"""The small lookups: trace_env_var, infra_diff and verify_context."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from engram.config import EngramError
from engram.graph import trace_env_var
from engram.host import local_path
from engram.redact import redact_value

from .respond import ToolProblem, fit, shorten
from .targets import not_found

if TYPE_CHECKING:
    from engram.config import Config

MAX_DAYS = 3650


def build_env_trace(conn: sqlite3.Connection, name: str) -> dict[str, Any]:
    name = name.removeprefix("$").strip("{}")
    data = trace_env_var(conn, name)
    if not (data["defined_in"] or data["referenced_in"]):
        other = conn.execute(
            "SELECT DISTINCT name FROM entity WHERE lower(name) = lower(?) AND entity_type IN "
            "('env_var', 'env_def', 'env_ref', 'env_use')", (name,)).fetchone()
        if not other:
            return not_found(conn, name, "env var")
        name = other["name"]
        data = trace_env_var(conn, name)

    defined = [{"file": r["file_path"], "project": r["project_path"] or "",
                "value": shorten(redact_value(name, r["value"]), 200)} for r in data["defined_in"]]
    read = [{"file": r["file_path"], "project": r["project_path"] or ""}
            for r in data["referenced_in"]]
    payload: dict[str, Any] = {
        "var_name": name, "found": True,
        "defined_count": len(defined), "referenced_count": len(read),
        "defined_in": defined, "referenced_in": read,
    }
    if not defined:
        payload["note"] = "Read by code but not defined in any indexed file."
    elif not read:
        payload["note"] = "Defined, but no indexed code reads it by name."
    return fit(payload)


def build_infra_diff(conn: sqlite3.Connection, days: int) -> dict[str, Any]:
    if not 1 <= days <= MAX_DAYS:
        raise ToolProblem("bad_arguments",
                          f"days is {shorten(str(days), 20)}; use a whole number from 1 to {MAX_DAYS}.")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    rows = conn.execute(
        "SELECT f.path, f.modified_at, f.risk_tier, p.name AS project FROM file f "
        "LEFT JOIN project p ON p.path = f.project_path WHERE f.modified_at >= ? "
        "ORDER BY f.modified_at DESC, f.path", (cutoff,)).fetchall()
    indexed = conn.execute("SELECT max(last_indexed) FROM project").fetchone()[0]
    shown = rows[:500]
    return fit({
        "window_days": days,
        "indexed_at": indexed or "",
        "count": len(rows),
        "files": [{"file": r["path"], "modified_at": r["modified_at"], "risk_tier": r["risk_tier"],
                   "project": r["project"] or ""} for r in shown],
    }, omitted={"files": len(rows) - len(shown)})


def build_verification(conn: sqlite3.Connection, config: "Config", file_path: str) -> dict[str, Any]:
    from engram.output.codified import detect_drift, verify_emission

    if not file_path:
        raise ToolProblem("bad_arguments", "file_path is empty.")
    path = Path(os.path.abspath(local_path(file_path)))
    result = verify_emission(conn, config, path)
    if result["emitted_at"] is None and (old := _old_record(conn, result["path"])):
        result.update(emitted_at=old["emitted_at"], reason=(
            "an older version of Engram wrote it, with a signature this one cannot check; run "
            "`engram emit-agents-md` to write it again"))
    answer = {"file_path": result["path"], "verified": result["status"] == "verified",
              "status": result["status"], "message": result["reason"]}
    if result["emitted_at"]:
        answer["emitted_at"] = result["emitted_at"]
    if result["status"] == "tampered":
        answer["hint"] = "Do not rely on this section until a person has reviewed the change."
    elif result["status"] == "verified":
        try:
            answer["up_to_date"] = not detect_drift(conn, config, path)["drift"]
        except EngramError:  # its repo is no longer indexed, so there is nothing to compare
            answer["up_to_date"] = False
        if not answer["up_to_date"]:
            answer["hint"] = "The index has changed since. `engram emit-agents-md` refreshes the file."
    return answer


def _old_record(conn: sqlite3.Connection, path: str) -> sqlite3.Row | None:
    """Up to 0.4 the record held the path as it was typed, and a signature without a key id."""
    if not os.path.exists(path):
        return None
    for row in conn.execute("SELECT path, emitted_at FROM emission WHERE signature NOT LIKE '%:%' "
                            "ORDER BY emitted_at DESC").fetchall():
        typed = os.path.normpath(row["path"])
        if os.path.realpath(typed) == path if os.path.isabs(typed) else path.endswith(os.sep + typed):
            return row
    return None
