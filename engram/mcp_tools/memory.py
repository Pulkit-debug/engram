"""remember, recall, forget: notes that outlive a session.

recall uses the FTS5 index that schema.sql keeps in step with the memory table.
Each query word is looked up on its own, so "postgres timeout prod" finds "prod
postgres hit a connection timeout", and no query syntax can cause an error.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any

from engram.redact import redact_text

from .respond import MAX_BYTES, ToolProblem, size

TYPES = ("observation", "decision", "convention", "error", "runbook")
MAX_CONTENT = 10_000
DEFAULT_LIMIT, MAX_LIMIT = 10, 50

# Words that say nothing about the topic. Dropped unless the query has nothing else.
_STOPWORDS = frozenset(
    "a about an and any are as at be been but by can did do does for from had has have how i if in "
    "into is it its me my no not of on or our should so that the their them then there these this to "
    "was we were what when where which who why will with you your".split())


def remember(conn: sqlite3.Connection, content: str, memory_type: str, service: str,
             project: str, file_path: str) -> dict[str, Any]:
    if not content:
        raise ToolProblem("bad_arguments", "content is empty. Pass the text to remember.")
    if memory_type not in TYPES:
        raise ToolProblem("bad_arguments", f"memory_type '{memory_type}' is not one of: "
                                           f"{', '.join(TYPES)}. Nothing was stored.")
    stored = redact_text(content)
    key = (stored, memory_type, service, project, file_path)
    now = datetime.now(timezone.utc).isoformat()
    existing = conn.execute(
        "SELECT id FROM memory WHERE content = ? AND memory_type = ? AND service_name = ? "
        "AND project_path = ? AND file_path = ?", key).fetchone()
    if existing:
        memory_id = existing["id"]
        conn.execute("UPDATE memory SET accessed_at = ?, access_count = access_count + 1 "
                     "WHERE id = ?", (now, memory_id))
    else:
        memory_id = hashlib.sha256("\0".join(key).encode("utf-8")).hexdigest()[:16]
        conn.execute(
            "INSERT INTO memory(id, content, memory_type, source, service_name, project_path, "
            "file_path, created_at, accessed_at, access_count, importance) "
            "VALUES (?, ?, ?, 'mcp', ?, ?, ?, ?, ?, 0, 1.0) ON CONFLICT(id) DO NOTHING",
            (memory_id, stored, memory_type, service, project, file_path, now, now))
    result: dict[str, Any] = {"stored": True, "id": memory_id, "memory_type": memory_type}
    if existing:
        result["note"] = "This was already stored."
    if stored != content:
        result["redacted"] = "What looked like a credential was replaced with <redacted>."
    return result


def recall(conn: sqlite3.Connection, query: str, service: str, limit: int) -> dict[str, Any]:
    limit = min(limit, MAX_LIMIT) if limit > 0 else DEFAULT_LIMIT
    ids = _search(conn, query, service)
    result: dict[str, Any] = {"query": query, "count": 0, "memories": []}
    if service:
        result["service"] = service
    used = size(result)
    for memory_id in ids[:limit]:
        row = conn.execute("SELECT id, content, memory_type, service_name, project_path, file_path, "
                           "created_at FROM memory WHERE id = ?", (memory_id,)).fetchone()
        if row is None:
            continue
        item = {k: row[k] for k in row.keys() if row[k] != ""}
        item["content"] = redact_text(item.get("content", ""))
        used += size(item)
        # The best match always comes whole, however long it is.
        if result["memories"] and used > MAX_BYTES:
            break
        result["memories"].append(item)
    result["count"] = len(result["memories"])
    if len(ids) > result["count"]:
        result["more"] = len(ids) - result["count"]
    if not ids:
        result["note"] = _why_empty(conn, query, service)
    return result


def _search(conn: sqlite3.Connection, query: str, service: str) -> list[str]:
    """Matching ids: most query words matched first, then best rank, then newest."""
    order = {r["id"]: i for i, r in enumerate(conn.execute(
        "SELECT id FROM memory WHERE ? = '' OR service_name = ? COLLATE NOCASE "
        "ORDER BY created_at DESC, id", (service, service)))}
    if not query:
        return list(order)
    words = list(dict.fromkeys(re.findall(r"\w+", query.lower())))
    words = ([w for w in words if w not in _STOPWORDS] or words)[:32]

    hits: dict[str, list[float]] = {}
    for word in words:
        # Quoted, so it is always a plain term. The star also finds longer forms.
        for row in conn.execute("SELECT memory_id, rank FROM memory_fts WHERE memory_fts MATCH ?",
                                (f'"{word}" *',)):
            if row["memory_id"] in order:
                seen = hits.setdefault(row["memory_id"], [0, 0.0])
                seen[0] += 1
                seen[1] += row["rank"]
    if hits:
        return sorted(hits, key=lambda i: (-hits[i][0], hits[i][1], order[i]))
    # FTS5 indexes a run of Chinese or Japanese text as one word, and drops
    # symbols. Fall back to looking for the text itself.
    needles = words or [query.lower()]
    return [i for i in order if any(
        n in _content(conn, i).lower() for n in needles if len(n) > 1 or not n.isascii())]


def _content(conn: sqlite3.Connection, memory_id: str) -> str:
    row = conn.execute("SELECT content FROM memory WHERE id = ?", (memory_id,)).fetchone()
    return row["content"] if row else ""


def _why_empty(conn: sqlite3.Connection, query: str, service: str) -> str:
    if service:
        elsewhere = len(_search(conn, query, ""))
        if elsewhere:
            return (f"Nothing for service '{service}', but {elsewhere} memory(s) match without "
                    "the service filter.")
    total = conn.execute("SELECT count(*) FROM memory").fetchone()[0]
    return (f"None of the {total} stored memories match. An empty query lists the most recent."
            if total else "No memories are stored yet.")


def forget(conn: sqlite3.Connection, memory_id: str) -> dict[str, Any]:
    if not memory_id:
        raise ToolProblem("bad_arguments", "memory_id is empty. recall returns ids.")
    conn.execute("PRAGMA secure_delete = ON")
    deleted = conn.execute("DELETE FROM memory WHERE id = ?", (memory_id,)).rowcount > 0
    if not deleted:
        return {"id": memory_id, "deleted": False,
                "note": "No memory has this id. Use an id returned by recall or remember."}
    # Merging the index is what drops the deleted words from it.
    conn.execute("INSERT INTO memory_fts(memory_fts) VALUES ('optimize')")
    return {"id": memory_id, "deleted": True}
