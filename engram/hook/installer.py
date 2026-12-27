"""Install the Engram PreToolUse hook into an agent harness.

Currently supports: Claude Code (~/.claude/settings.json).

Claude Code's hook config shape (Anthropic docs):

  {
    "hooks": {
      "PreToolUse": [
        {
          "matcher": "Bash",
          "hooks": [
            {"type": "command", "command": "/path/to/engram-hook", "timeout": 15}
          ]
        }
      ]
    }
  }

We mutate ONLY:
  1. settings.hooks.PreToolUse — append our matcher entry if it isn't
     already present;
  2. inside it, the engram command line — overwrite if it exists, leave
     other hooks alone.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

from engram.install import _write_atomic


def _claude_settings_path() -> Path:
    """Where Claude Code reads PreToolUse hook config from."""
    return Path.home() / ".claude" / "settings.json"


def _quote(path: str) -> str:
    """Claude Code runs the command through a shell; ~/Library/Application Support has a space."""
    if os.name == "nt":
        return f'"{path}"' if " " in path else path
    return shlex.quote(path)


def _engram_command() -> str:
    """The shell command Claude Code will invoke."""
    # The dedicated script skips the CLI's imports, and this runs before every Bash call.
    from engram.install import own_script

    direct = own_script("engram-hook")
    if direct:
        return _quote(direct)
    return f"{_quote(sys.executable)} -m engram.hook.main"


def _is_ours(hook: Any) -> bool:
    if not (isinstance(hook, dict) and hook.get("type") == "command"
            and isinstance(hook.get("command"), str)):
        return False
    command = hook["command"].rstrip("'\"")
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

    engram_cmd = _engram_command()
    desired_hook = {"type": "command", "command": engram_cmd, "timeout": 15}

    # Find an existing Bash matcher (whether or not it has our hook).
    bash_matcher_idx = -1
    for i, matcher in enumerate(pre_tool_use):
        if isinstance(matcher, dict) and matcher.get("matcher") == "Bash":
            bash_matcher_idx = i
            break

    action = "unchanged"

    if bash_matcher_idx == -1:
        # No Bash matcher yet — add one.
        pre_tool_use.append({"matcher": "Bash", "hooks": [desired_hook]})
        action = "created"
    else:
        matcher = pre_tool_use[bash_matcher_idx]
        hook_list = matcher.setdefault("hooks", [])
        if not isinstance(hook_list, list):
            return {"error": "hooks.PreToolUse[*].hooks must be a list"}

        # Look for an existing engram hook entry.
        engram_idx = -1
        for j, h in enumerate(hook_list):
            if _is_ours(h):
                engram_idx = j
                break

        if engram_idx == -1:
            hook_list.append(desired_hook)
            action = "created"
        elif hook_list[engram_idx] != desired_hook:
            hook_list[engram_idx] = desired_hook
            action = "updated"

    if not dry_run and action != "unchanged":
        _write_atomic(cfg_path, json.dumps(config, indent=2, ensure_ascii=False) + "\n")

    return {
        "target": target,
        "config_path": str(cfg_path),
        "action": action,
        "dry_run": dry_run,
        "command": engram_cmd,
        "matcher_summary": f"hooks.PreToolUse[matcher=Bash] → '{engram_cmd}'",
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

    changed = False
    for matcher in pre:
        if not isinstance(matcher, dict):
            continue
        if matcher.get("matcher") != "Bash":
            continue
        hook_list = matcher.get("hooks") or []
        if not isinstance(hook_list, list):
            continue
        before = len(hook_list)
        matcher["hooks"] = [h for h in hook_list if not _is_ours(h)]
        if len(matcher["hooks"]) != before:
            changed = True

    if changed:
        # Leave no empty shell behind.
        config["hooks"]["PreToolUse"] = [
            m for m in pre if not (isinstance(m, dict) and m.get("hooks") == [])]
        _write_atomic(cfg_path, json.dumps(config, indent=2, ensure_ascii=False) + "\n")
        return {"target": target, "action": "removed", "config_path": str(cfg_path)}
    return {"target": target, "action": "noop", "config_path": str(cfg_path)}
