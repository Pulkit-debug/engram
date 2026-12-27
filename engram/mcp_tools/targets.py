"""Working out what an agent means by a target, and what to say when nothing matches."""

from __future__ import annotations

import difflib
import os
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from engram.host import local_path
from engram.safety.resolve import like_escape, resolve

from .respond import ToolProblem


@dataclass
class Match:
    resources: list[dict[str, Any]] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    how: str = ""

    def __bool__(self) -> bool:
        return bool(self.resources or self.files)


def find(conn: sqlite3.Connection, target: str) -> Match:
    """Resources and files a target refers to. Falsy when nothing matches."""
    # "k8s:Deployment payments" is how responses print a node, so it comes back as input.
    kind, _, name = target.partition(" ")
    if name:
        rows = conn.execute("SELECT uid FROM resource WHERE lower(kind) = lower(?) AND name = ?",
                            (kind, name.strip())).fetchall()
        found = [r for row in rows for r in resolve(conn, row["uid"])[0]]
        if not found and ":" not in kind:
            found, _ = resolve(conn, f"{kind}/{name.strip()}")
        if found:
            return Match(found, _files_of(found), "kind and name")

    cwd = os.getcwd()
    resources, how = resolve(conn, target, cwd=cwd)
    if resources and "path" not in how:
        return Match(resources, _files_of(resources), how)
    # A path can also name files that declare no resource, such as main.py.
    files = _files_at(conn, target, cwd)
    if files:
        inside = set(files)
        return Match([r for r in resources if r["file_path"] in inside] or resources, files,
                     how or "path")
    return Match(resources, _files_of(resources), how)


def _files_of(resources: list[dict[str, Any]]) -> list[str]:
    return sorted({r["file_path"] for r in resources})


def _files_at(conn: sqlite3.Connection, target: str, cwd: str) -> list[str]:
    path = os.path.normpath(os.path.join(cwd, local_path(target)))
    for p in dict.fromkeys((path, os.path.realpath(path))):
        rows = conn.execute(
            "SELECT path FROM file WHERE path = ? OR substr(path, 1, ?) = ? ORDER BY path",
            (p, len(p) + 1, p.rstrip("/\\") + os.sep)).fetchall()
        # The directory the server runs in is not something the agent named.
        if rows and p != cwd:
            return [r["path"] for r in rows]
    tail = "/" + re.sub(r"^(\./)+", "", target.replace("\\", "/")).strip("/")
    if tail == "/":
        return []
    for pattern in (like_escape(tail), like_escape(tail) + "/%"):
        rows = conn.execute("SELECT path FROM file WHERE replace(path, '\\', '/') LIKE ? "
                            "ESCAPE '\\' ORDER BY path", ("%" + pattern,)).fetchall()
        if rows:
            return [r["path"] for r in rows]
    return []


def require_graph(conn: sqlite3.Connection) -> None:
    """Refuse to answer from an empty graph: 'nothing found' would read as 'nothing exists'."""
    if not conn.execute("SELECT EXISTS (SELECT 1 FROM file) OR EXISTS (SELECT 1 FROM resource)"
                        ).fetchone()[0]:
        raise ToolProblem("not_indexed", "Engram has not indexed anything yet, so it cannot answer.",
                          hint="Run `engram index --path <repo directory>`, then call this again.")


def not_found(conn: sqlite3.Connection, target: str, what: str = "resource, service or file",
              **extra: Any) -> dict[str, Any]:
    closest = close_matches(conn, target)
    return {
        "target": target, "found": False, **extra,
        "message": f"No {what} matching '{target}' is in the index. It may still exist.",
        "closest": closest,
        "hint": ("Call again with one of `closest`" if closest else "Check the spelling")
                + ", or run `engram index --path <repo directory>` if its files are not indexed.",
    }


def close_matches(conn: sqlite3.Connection, target: str, limit: int = 5) -> list[str]:
    """Known names that look like the target: ones that contain it first, then typos."""
    basename = re.split(r"[/\\]", target.strip("\"'` ").rstrip("/\\"))[-1].lower()
    rows = conn.execute("SELECT path FROM file WHERE lower(name) = ? ORDER BY path LIMIT ?",
                        (basename, limit)).fetchall()
    if rows:
        return [r["path"] for r in rows]
    names = sorted((r[0] for r in conn.execute(
        "SELECT DISTINCT name FROM resource WHERE name <> '' UNION SELECT name FROM technology "
        "UNION SELECT DISTINCT name FROM file UNION SELECT DISTINCT name FROM entity WHERE "
        "entity_type IN ('env_var', 'env_def', 'env_ref', 'env_use')")), key=len)[:20_000]
    # The whole thing first, then "orders" out of "aws_db_instance.orders".
    for needle in dict.fromkeys((basename, re.split(r"[.\s]", basename)[-1])):
        if not needle:
            continue
        inside = [n for n in names if needle in n.lower()] if len(needle) > 2 else []
        # Compare with the start of each name too, so "checkot" finds "checkoutservice".
        keys: dict[str, list[str]] = {}
        for n in names:
            for key in {n.lower(), n.lower()[:len(needle) + 1]}:
                keys.setdefault(key, []).append(n)
        typos = difflib.get_close_matches(needle, keys, n=limit, cutoff=0.75)
        found = list(dict.fromkeys(inside[:limit] + [n for t in typos for n in keys[t]]))
        if found:
            return found[:limit]
    return []
