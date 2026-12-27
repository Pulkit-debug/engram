"""Install the Engram PreToolUse hook into an agent harness.

Currently supports: Claude Code (~/.claude/settings.json).

Claude Code's hook config shape (Anthropic docs):

  {
    "hooks": {
      "PreToolUse": [
        {
          "matcher": "Bash|PowerShell",
          "hooks": [
            {"type": "command", "command": "/path/to/engram-hook", "timeout": 15}
          ]
        }
      ]
    }
  }

We mutate ONLY:
  1. settings.hooks.PreToolUse — append our entry, or update it if it is out of date;
  2. an older entry of ours under another matcher — moved to the current one.
Other hooks are left alone.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

from engram.install import _write_atomic


# Claude Code on Windows has a PowerShell tool next to Bash.
MATCHER = "Bash|PowerShell"


def _claude_settings_path() -> Path:
    """Where Claude Code reads PreToolUse hook config from."""
    return Path.home() / ".claude" / "settings.json"


def _desired_hook() -> dict[str, Any]:
    """The entry Claude Code will run.

    On Windows `args` makes Claude Code start the program itself. A shell would be Git Bash
    or PowerShell depending on the machine; Git Bash drops the backslashes of an unquoted
    path, PowerShell does not run a quoted one, and a hook that fails to start stops nothing.
    """
    from engram.install import own_script

    # The dedicated script skips the CLI's imports, and this runs before every command.
    direct = own_script("engram-hook")
    argv = [direct] if direct else [sys.executable, "-m", "engram.hook.main"]
    if os.name == "nt":
        return {"type": "command", "command": argv[0].replace("\\", "/"), "args": argv[1:],
                "timeout": 15}
    # ~/Library/Application Support has a space.
    return {"type": "command", "command": shlex.join(argv), "timeout": 15}


def _is_ours(hook: Any) -> bool:
    if not (isinstance(hook, dict) and hook.get("type") == "command"
            and isinstance(hook.get("command"), str)):
        return False
    args = hook.get("args")
    command = " ".join([hook["command"], *map(str, args if isinstance(args, list) else [])])
    command = command.rstrip("'\"")
    return command.endswith(("engram-hook", "engram-hook.exe", "engram.hook.main")) or \
        ("engram" in command and command.endswith(" hook"))


def install_hook(target: str, *, dry_run: bool = False) -> dict[str, Any]:
    """Idempotently install the hook. Returns a dict with action + path."""
    if target != "claude-code":
        return {"error": f"target '{target}' not supported (only 'claude-code' for now)"}

    cfg_path = _claude_settings_path()
    config: dict[str, Any] = {}
    if cfg_path.exists():
        try:
            config = json.loads(cfg_path.read_text(encoding="utf-8-sig") or "{}")
        except json.JSONDecodeError:
            return {"error": f"existing config at {cfg_path} is not valid JSON"}

    if not isinstance(config, dict):
        return {"error": f"expected object at root of {cfg_path}, got {type(config).__name__}"}

    hooks = config.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        return {"error": f"unexpected shape at 'hooks' in {cfg_path}"}

    pre_tool_use = hooks.setdefault("PreToolUse", [])
    if not isinstance(pre_tool_use, list):
        return {"error": f"unexpected shape at 'hooks.PreToolUse' in {cfg_path}"}

    for entry in pre_tool_use:
        if isinstance(entry, dict) and not isinstance(entry.get("hooks", []), list):
            return {"error": "hooks.PreToolUse[*].hooks must be a list"}

    desired = _desired_hook()
    ours = [(entry.get("matcher"), hook) for entry in pre_tool_use if isinstance(entry, dict)
            for hook in entry.get("hooks", []) if _is_ours(hook)]
    if ours == [(MATCHER, desired)]:
        action = "unchanged"
    else:
        action = "updated" if ours else "created"
        _remove_ours(pre_tool_use)
        entry = next((e for e in pre_tool_use
                      if isinstance(e, dict) and e.get("matcher") == MATCHER), None)
        if entry is None:
            entry = {"matcher": MATCHER}
            pre_tool_use.append(entry)
        entry.setdefault("hooks", []).append(desired)

    if not dry_run and action != "unchanged":
        _write_atomic(cfg_path, json.dumps(config, indent=2, ensure_ascii=False) + "\n")

    return {
        "target": target,
        "config_path": str(cfg_path),
        "action": action,
        "dry_run": dry_run,
        "command": desired["command"],
        "matcher_summary": f"hooks.PreToolUse[matcher={MATCHER}] → '{desired['command']}'",
    }


def uninstall_hook(target: str) -> dict[str, Any]:
    """Remove the engram hook from a target. Idempotent."""
    if target != "claude-code":
        return {"error": f"target '{target}' not supported"}

    cfg_path = _claude_settings_path()
    if not cfg_path.exists():
        return {"target": target, "action": "noop", "config_path": str(cfg_path)}

    try:
        config = json.loads(cfg_path.read_text(encoding="utf-8-sig") or "{}")
    except json.JSONDecodeError:
        return {"error": "config is not valid JSON"}

    pre = (config.get("hooks") or {}).get("PreToolUse", [])
    if not isinstance(pre, list):
        return {"target": target, "action": "noop", "config_path": str(cfg_path)}

    if _remove_ours(pre):
        _write_atomic(cfg_path, json.dumps(config, indent=2, ensure_ascii=False) + "\n")
        return {"target": target, "action": "removed", "config_path": str(cfg_path)}
    return {"target": target, "action": "noop", "config_path": str(cfg_path)}


def _remove_ours(pre_tool_use: list[Any]) -> bool:
    """Take our hook out of every entry, and drop an entry that held nothing else."""
    changed = False
    for entry in list(pre_tool_use):
        if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
            continue
        kept = [h for h in entry["hooks"] if not _is_ours(h)]
        if len(kept) == len(entry["hooks"]):
            continue
        changed = True
        entry["hooks"] = kept
        if not kept:
            pre_tool_use.remove(entry)
    return changed
