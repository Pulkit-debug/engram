"""A local record of the commands the hook stopped or questioned. `engram log` shows it."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_MAX_BYTES = 1_000_000


def journal_path(data_dir: Path) -> Path:
    return data_dir / "decisions.jsonl"


def record(data_dir: Path, result: Any, *, agent: str, cwd: str, action: str = "") -> None:
    """Append one line. Never raises: a full disk must not change the answer.

    The operation and target are kept, not the whole command, which could hold a password.
    """
    if os.environ.get("ENGRAM_HOOK_NO_LOG") or not data_dir.is_dir():
        return
    try:
        from engram.redact import redact_text

        path = journal_path(data_dir)
        line = json.dumps({
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "agent": agent,
            "action": action or result.action, "operation": redact_text(result.operation)[:200],
            "target": redact_text(result.target)[:200], "environment": result.environment,
            "dependents": len(result.dependents), "cwd": cwd})
        if path.exists() and path.stat().st_size > _MAX_BYTES:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            path.write_text("\n".join(lines[len(lines) // 2:]) + "\n", encoding="utf-8")
        with open(os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600), "a",
                  encoding="utf-8") as f:
            f.write(line + "\n")
    except (OSError, ValueError):
        pass


def read(data_dir: Path) -> list[dict[str, Any]]:
    """Every readable entry, oldest first."""
    try:
        text = journal_path(data_dir).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    entries = []
    for line in text.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and "at" in entry and "action" in entry:
            entries.append(entry)
    return entries
