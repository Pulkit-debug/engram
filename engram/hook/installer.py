"""Install the Engram hook into coding agents, so it checks every shell command they run.

| Agent       | File                                | Event                |
|-------------|-------------------------------------|----------------------|
| Claude Code | ~/.claude/settings.json             | PreToolUse           |
| Codex       | ~/.codex/hooks.json                 | PreToolUse           |
| Copilot CLI | ~/.copilot/hooks/engram.json        | PreToolUse           |
| Cursor      | ~/.cursor/hooks.json                | beforeShellExecution |

Only our own entry is added, updated or removed. Everything else in these files stays.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from engram.install import _env_dir, _write_atomic

# Claude Code on Windows has a PowerShell tool next to Bash.
MATCHER = "Bash|PowerShell"
_TIMEOUT_S = 15


@dataclass(frozen=True)
class Agent:
    name: str
    label: str
    path: Path
    evidence: Path          # this existing means the agent is installed
    program: str            # or this being on PATH
    after: str              # what the user does next

    def found(self) -> bool:
        return self.evidence.exists() or bool(shutil.which(self.program))


def _claude_settings_path() -> Path:
    """Where Claude Code reads PreToolUse hook config from."""
    return Path.home() / ".claude" / "settings.json"


def agents() -> dict[str, Agent]:
    home = Path.home()
    codex = _env_dir("CODEX_HOME", home / ".codex")
    copilot = _env_dir("COPILOT_HOME", home / ".copilot")
    settings = _claude_settings_path()
    return {a.name: a for a in (
        Agent("claude-code", "Claude Code", settings, settings.parent, "claude",
              "Restart Claude Code so it picks up the hook."),
        Agent("codex", "Codex", codex / "hooks.json", codex, "codex",
              "Start Codex, open /hooks and trust the Engram hook. Codex skips it until you do."),
        Agent("copilot", "Copilot CLI", copilot / "hooks" / "engram.json", copilot, "copilot",
              "Restart Copilot CLI so it picks up the hook."),
        Agent("cursor", "Cursor", home / ".cursor" / "hooks.json", home / ".cursor", "cursor",
              "Restart Cursor so it picks up the hook."),
    )}


# ---------------------------------------------------------------------------
# What to install
# ---------------------------------------------------------------------------

def _argv(agent: str) -> list[str]:
    from engram.install import own_script

    # The dedicated script skips the CLI's imports, and this runs before every command.
    direct = own_script("engram-hook")
    argv = [direct] if direct else [sys.executable, "-m", "engram.hook.main"]
    return argv if agent == "claude-code" else [*argv, "--agent", agent]


def _powershell(argv: list[str]) -> str:
    # PowerShell only runs a quoted path after `&`.
    return "& " + " ".join("'" + word.replace("'", "''") + "'" for word in argv)


def _desired_hook(agent: str = "claude-code") -> dict[str, Any]:
    """The entry the agent will run. An entry that fails to start stops nothing."""
    argv = _argv(agent)
    windows = os.name == "nt"
    if agent == "copilot":
        return {"type": "command", "matcher": MATCHER, "bash": shlex.join(argv),
                "powershell": _powershell(argv), "timeoutSec": _TIMEOUT_S}
    if agent == "cursor":
        return {"command": _powershell(argv) if windows else shlex.join(argv), "timeout": _TIMEOUT_S}
    if windows and agent == "claude-code":
        # `args` makes Claude Code start the program itself. A shell would be Git Bash or
        # PowerShell depending on the machine; Git Bash drops the backslashes of an unquoted
        # path, and PowerShell does not run a quoted one.
        return {"type": "command", "command": argv[0].replace("\\", "/"), "args": argv[1:],
                "timeout": _TIMEOUT_S}
    # ~/Library/Application Support has a space.
    command = subprocess.list2cmdline(argv) if windows else shlex.join(argv)
    return {"type": "command", "command": command, "timeout": _TIMEOUT_S}


def _is_ours(hook: Any) -> bool:
    if not isinstance(hook, dict):
        return False
    args = hook.get("args")
    for key in ("command", "bash", "powershell"):
        if not isinstance(hook.get(key), str):
            continue
        command = " ".join([hook[key], *map(str, args if isinstance(args, list) else [])])
        command = re.sub(r"['\"]?\s+['\"]?--agent['\"]?\s+['\"]?[\w-]+['\"]?$", "", command)
        command = command.rstrip("'\"").lower()        # Windows finds engram-hook.EXE on PATH
        if command.endswith(("engram-hook", "engram-hook.exe", "engram.hook.main")) or \
                ("engram" in command and command.endswith(" hook")):
            return True
    return False


# ---------------------------------------------------------------------------
# Editing the files
# ---------------------------------------------------------------------------

class _Refused(Exception):
    """The file is not shaped as documented. It has not been touched."""


def _load(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        config = json.loads(path.read_text(encoding="utf-8-sig") or "{}")
    except (json.JSONDecodeError, UnicodeError):
        raise _Refused(f"existing config at {path} is not valid JSON") from None
    if not isinstance(config, dict):
        raise _Refused(f"expected object at root of {path}, got {type(config).__name__}")
    return config


def _entries(config: dict[str, Any], event: str, path: Path) -> list[Any]:
    hooks = config.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise _Refused(f"unexpected shape at 'hooks' in {path}")
    entries = hooks.setdefault(event, [])
    if not isinstance(entries, list):
        raise _Refused(f"unexpected shape at 'hooks.{event}' in {path}")
    return entries


def _remove_ours(entries: list[Any]) -> bool:
    """Take our hook out, and drop a matcher group that held nothing else."""
    before = json.dumps(entries)
    for entry in list(entries):
        if _is_ours(entry):
            entries.remove(entry)
        elif isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
            kept = [h for h in entry["hooks"] if not _is_ours(h)]
            if len(kept) != len(entry["hooks"]):
                entry["hooks"] = kept
                if not kept:
                    entries.remove(entry)
    return json.dumps(entries) != before


def _event(agent: str) -> str:
    return "beforeShellExecution" if agent == "cursor" else "PreToolUse"


def install_hook(target: str, *, dry_run: bool = False) -> dict[str, Any]:
    """Idempotently install the hook. Returns a dict with action + path."""
    agent = agents().get(target)
    if not agent:
        return {"target": target, "error": f"target '{target}' not supported ({', '.join(agents())})"}
    try:
        config = _load(agent.path)
        entries = _entries(config, _event(target), agent.path)
        if any(isinstance(e, dict) and not isinstance(e.get("hooks", []), list) for e in entries):
            raise _Refused(f"hooks.{_event(target)}[*].hooks must be a list")
    except _Refused as exc:
        return {"target": target, "error": str(exc)}

    before = json.dumps(config, sort_keys=True)
    had_ours = _remove_ours(json.loads(json.dumps(entries)))
    desired = _desired_hook(target)
    if target in ("cursor", "copilot"):
        config.setdefault("version", 1)
        wanted: dict[str, Any] = desired
        present = [e for e in entries if _is_ours(e)] == [desired]
    else:
        wanted = {"matcher": MATCHER, "hooks": [desired]}
        present = [(e.get("matcher"), h) for e in entries if isinstance(e, dict)
                   for h in e.get("hooks", []) if _is_ours(h)] == [(MATCHER, desired)]
    if not present:
        _remove_ours(entries)
        entries.append(wanted)
    action = "unchanged" if json.dumps(config, sort_keys=True) == before else \
        "updated" if had_ours else "created"
    if not dry_run and action != "unchanged":
        agent.path.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(agent.path, json.dumps(config, indent=2, ensure_ascii=False) + "\n")
    return {"target": target, "config_path": str(agent.path), "action": action, "dry_run": dry_run,
            "command": desired.get("command") or desired.get("bash"), "after": agent.after}


def uninstall_hook(target: str) -> dict[str, Any]:
    """Remove the engram hook from a target. Idempotent."""
    agent = agents().get(target)
    if not agent:
        return {"target": target, "error": f"target '{target}' not supported"}
    result = {"target": target, "action": "noop", "config_path": str(agent.path)}
    if not agent.path.exists():
        return result
    try:
        config = _load(agent.path)
        entries = _entries(config, _event(target), agent.path)
    except _Refused as exc:
        return {"target": target, "error": str(exc)}
    if not _remove_ours(entries):
        return result
    if target == "copilot" and not entries:
        agent.path.unlink()         # this file is ours alone
    else:
        _write_atomic(agent.path, json.dumps(config, indent=2, ensure_ascii=False) + "\n")
    return {**result, "action": "removed"}


def _plugin_is_on(settings: Path) -> bool:
    plugins = _load(settings).get("enabledPlugins")
    return isinstance(plugins, dict) and any(
        on and name.startswith("engram@") for name, on in plugins.items())


def hook_state(target: str) -> str:
    """"" when the agent's settings hold our current entry and it works, else what is wrong."""
    agent = agents()[target]
    result = install_hook(target, dry_run=True)
    if "error" in result:
        return str(result["error"])
    if result["action"] == "created" and target == "claude-code" and _plugin_is_on(agent.path):
        return ""                       # the plugin brings the same hook
    if result["action"] == "created":
        return "not protected. Run `engram hook-install`."
    if result["action"] == "updated":
        return "its hook is from another Engram install. Run `engram hook-install` to refresh it."
    problem = test_hook(target)
    if problem:
        return f"the hook in {agent.path} does not start: {problem}"
    return ""


def test_hook(target: str) -> str:
    """Start the installed entry the way the agent does. "" if it blocks a production delete."""
    hook = _desired_hook(target)
    command = "kubectl delete namespace prod"
    payload: dict[str, Any] = {"cwd": str(Path.home()), "hook_event_name": _event(target)}
    payload |= {"command": command} if target == "cursor" else \
        {"tool_name": "Bash", "tool_input": {"command": command}}
    env = {k: v for k, v in os.environ.items() if k != "ENGRAM_HOOK_ALLOW"}
    env["ENGRAM_HOOK_NO_LOG"] = "1"
    argv: list[str] | str
    if "args" in hook:
        argv = [hook["command"], *hook["args"]]
    elif os.name == "nt" and target in ("cursor", "copilot"):
        argv = ["powershell", "-NoProfile", "-Command", hook.get("powershell") or hook["command"]]
    else:
        argv = hook.get("bash") or hook["command"]
    try:
        out = subprocess.run(argv, shell=isinstance(argv, str), input=json.dumps(payload).encode(),
                             capture_output=True, env=env, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    said = (out.stdout + out.stderr).decode("utf-8", "replace").strip()
    if out.returncode == 2 or (out.returncode == 0 and '"deny"' in said):
        return ""
    return said[-500:] or f"it exited with code {out.returncode} and said nothing"


test_hook.__test__ = False  # type: ignore[attr-defined]  # not a pytest test
