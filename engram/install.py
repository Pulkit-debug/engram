"""One-line MCP install for the common agents.

Targets: claude-code, cursor, cline, codex, all.

Each target has a known config file path; we update it idempotently. We never
overwrite values for other servers — only the `engram` entry is touched.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class TargetSpec:
    name: str
    config_path: Path
    pointer_path: str   # JSON pointer (slash-separated) where mcpServers live


def _home() -> Path:
    return Path.home()


def _resolve_paths() -> dict[str, TargetSpec]:
    """Return the config paths for each supported target on the current OS."""
    home = _home()
    system = platform.system()

    if system == "Darwin":
        vscode_user = home / "Library/Application Support/Code/User"
    elif system == "Windows":
        vscode_user = home / "AppData/Roaming/Code/User"
    else:
        vscode_user = home / ".config/Code/User"

    return {
        # User-scoped servers. Claude Code does not read ~/.claude/mcp.json.
        "claude-code": TargetSpec("claude-code", home / ".claude.json", "mcpServers"),
        "cursor": TargetSpec("cursor", home / ".cursor/mcp.json", "mcpServers"),
        "cline": TargetSpec(
            "cline",
            vscode_user / "globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json",
            "mcpServers",
        ),
        "codex": TargetSpec("codex", home / ".codex/config.toml", "mcp_servers"),
    }


def _write_atomic(path: Path, text: str) -> None:
    """Replace the file in one step and keep its permissions; these files hold other settings."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


_CODEX_BLOCK_RE = re.compile(r"(?ms)^\[mcp_servers\.engram(?:\.[^\]]*)?\]\n.*?(?=^\[|\Z)")


def _install_codex(spec: TargetSpec, entry: dict[str, Any], dry_run: bool) -> dict[str, Any]:
    """Codex uses TOML. Only the [mcp_servers.engram] block is added or replaced."""
    text = spec.config_path.read_text(encoding="utf-8") if spec.config_path.exists() else ""
    try:
        existing = tomllib.loads(text).get("mcp_servers", {}).get("engram")
    except tomllib.TOMLDecodeError:
        return {"error": f"existing config at {spec.config_path} is not valid TOML"}
    wanted = {"command": entry["command"], "args": entry["args"]}
    action = "unchanged" if existing == wanted else "updated" if existing else "created"
    if not dry_run and action != "unchanged":
        rest = _CODEX_BLOCK_RE.sub("", text).rstrip()
        block = (f"[mcp_servers.engram]\ncommand = {json.dumps(wanted['command'])}\n"
                 f"args = {json.dumps(wanted['args'])}\n")
        _write_atomic(spec.config_path, f"{rest}\n\n{block}" if rest else block)
    return {"target": spec.name, "config_path": str(spec.config_path),
            "action": action, "dry_run": dry_run, "entry": entry}


def _engram_entry() -> dict[str, Any]:
    """The MCP-server entry that points at the locally-installed engram CLI."""
    # Prefer the actual engram entry-point script.
    engram_bin = shutil.which("engram-mcp") or shutil.which("engram")
    if engram_bin:
        return {
            "command": engram_bin,
            "args": ["serve"] if Path(engram_bin).name == "engram" else [],
            "env": {},
        }
    # Fall back to invoking the module via current Python interpreter.
    return {
        "command": sys.executable,
        "args": ["-m", "engram.mcp_server"],
        "env": {},
    }


def install(target: str, *, dry_run: bool = False) -> dict[str, Any]:
    """Idempotently install the engram MCP server into a target client.

    Returns: { 'target': ..., 'config_path': ..., 'action': created|updated|unchanged,
               'dry_run': bool, 'entry': <the entry we'd write> }
    """
    targets = _resolve_paths()
    if target not in targets:
        return {"error": f"unknown target '{target}'. Known: {sorted(targets)}"}

    spec = targets[target]
    entry = _engram_entry()
    if target == "codex":
        return _install_codex(spec, entry, dry_run)

    # Load existing config (or start fresh).
    config: dict[str, Any] = {}
    if spec.config_path.exists():
        try:
            config = json.loads(spec.config_path.read_text(encoding="utf-8") or "{}")
        except json.JSONDecodeError:
            return {"error": f"existing config at {spec.config_path} is not valid JSON"}

    servers = config.setdefault(spec.pointer_path, {})
    if not isinstance(servers, dict):
        return {"error": f"unexpected shape at {spec.pointer_path}: {type(servers).__name__}"}

    existing = servers.get("engram")
    action = "unchanged"
    if existing != entry:
        servers["engram"] = entry
        action = "updated" if existing else "created"

    if not dry_run and action != "unchanged":
        _write_atomic(spec.config_path, json.dumps(config, indent=2, ensure_ascii=False) + "\n")

    return {
        "target": target,
        "config_path": str(spec.config_path),
        "action": action,
        "dry_run": dry_run,
        "entry": entry,
    }


def install_all(*, dry_run: bool = False) -> list[dict[str, Any]]:
    return [install(t, dry_run=dry_run) for t in _resolve_paths().keys()]


def uninstall(target: str) -> dict[str, Any]:
    """Remove the engram entry from a target's config (leaves other entries)."""
    targets = _resolve_paths()
    if target not in targets:
        return {"error": f"unknown target '{target}'"}
    spec = targets[target]
    if not spec.config_path.exists():
        return {"target": target, "action": "noop", "config_path": str(spec.config_path)}
    if target == "codex":
        text = spec.config_path.read_text(encoding="utf-8")
        rest = _CODEX_BLOCK_RE.sub("", text)
        if rest != text:
            _write_atomic(spec.config_path, rest)
        return {"target": target, "action": "removed" if rest != text else "noop",
                "config_path": str(spec.config_path)}
    try:
        config = json.loads(spec.config_path.read_text(encoding="utf-8") or "{}")
    except json.JSONDecodeError:
        return {"error": "config is not valid JSON"}
    servers = config.get(spec.pointer_path, {})
    if "engram" not in servers:
        return {"target": target, "action": "noop", "config_path": str(spec.config_path)}
    del servers["engram"]
    _write_atomic(spec.config_path, json.dumps(config, indent=2, ensure_ascii=False) + "\n")
    return {"target": target, "action": "removed", "config_path": str(spec.config_path)}
