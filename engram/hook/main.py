"""Hook entrypoint: a coding agent calls this before each shell command it runs.

Reads the tool call from stdin, finds the infrastructure commands in it, asks
blast_radius about them, and answers in the form the agent acts on. For Claude Code:

  allow   exit 0, no output. Claude Code's normal permission rules still apply.
  ask     exit 0, JSON on stdout with permissionDecision "ask": the user is
          prompted, with the reasons.
  deny    exit 2, reasons on stderr: the call is refused and Claude sees why.

Any other exit code is a "non-blocking error" to Claude Code: it runs the
command anyway. So this program must never answer with one.

`--agent codex|copilot|cursor` answers in the form those agents documented. Codex has no
"ask", so there a question becomes a refusal that says how to go ahead.

If Engram itself fails, a destructive command is turned into a question and
everything else is allowed; it is not a single point of failure for every Bash
call. ENGRAM_HOOK_STRICT=1 denies instead.

Override: ENGRAM_HOOK_ALLOW=red (or orange) in the environment Claude Code was
started from. The agent cannot set it from inside a command. Each use is logged.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

EXIT_ALLOW = 0
EXIT_BLOCK = 2


# The agent that is asking. They differ in what they send and in how they want the answer.
_NAMES = {"claude-code": "Claude Code", "codex": "Codex", "copilot": "Copilot CLI", "cursor": "Cursor"}
_agent = "claude-code"


def run(agent: str = "claude-code") -> int:
    """Read stdin, classify, assess, answer. Returns the exit code."""
    global _agent
    _agent = agent if agent in _NAMES else "claude-code"
    try:
        raw = _read_stdin()
        if not raw.strip():
            return EXIT_ALLOW
        payload = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        return _failed(f"could not read the hook input: {exc}", destructive=False)

    command = _extract_command(payload)
    if not command:
        return EXIT_ALLOW

    from engram.hook.classifier import classify_all, looks_destructive

    cwd = str(payload.get("cwd") or "")
    if not cwd and isinstance(payload.get("workspace_roots"), list) and payload["workspace_roots"]:
        cwd = str(payload["workspace_roots"][0])          # Cursor
    try:
        classes = {i.op_class for i in classify_all(command, cwd)}
    except Exception as exc:
        return _failed(f"could not read the command: {exc}", destructive=looks_destructive(command))
    # The usual case, answered before the database is even opened.
    if not classes - {"read"}:
        return EXIT_ALLOW

    try:
        result, note = _assess(command, cwd)
    except Exception as exc:
        return _failed(f"could not check this command: {exc}",
                       destructive="destructive" in classes)
    if result is None or result.action == "proceed":
        return EXIT_ALLOW

    override = os.environ.get("ENGRAM_HOOK_ALLOW", "").lower().strip()
    if override in ("red", "all") or (override == "orange" and result.action == "confirm"
                                      and result.risk_tier != "red"):
        _audit_override(result)
        _record(result, cwd, "overridden")
        return EXIT_ALLOW

    _record(result, cwd)
    text = _explain(result, note)
    return _deny(text) if result.action == "block" else _ask(text)


def _assess(command: str, cwd: str):
    from engram.config import load_config
    from engram.safety.blast_radius import assess_command

    cfg = load_config()
    if not cfg.db_path.exists():
        return (assess_command(None, command, cwd=cwd),
                "Engram has no index yet, so this is judged by names and paths only. "
                "Run `engram init --path <your repos>` for real dependency checks.")
    from engram.db import open_db

    conn = open_db(cfg)
    try:
        return assess_command(conn, command, cwd=cwd), ""
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Answers
# ---------------------------------------------------------------------------

def _say(text: str) -> None:
    # Windows consoles may not be UTF-8; a crash here would let the command run.
    try:
        print(text, file=sys.stderr)
    except UnicodeEncodeError:
        print(text.encode("ascii", "replace").decode(), file=sys.stderr)


def _deny(reason: str) -> int:
    if _agent == "cursor":
        print(json.dumps({"permission": "deny", "user_message": reason, "agent_message": reason}))
        return EXIT_ALLOW
    if _agent == "copilot":
        print(json.dumps({"permissionDecision": "deny", "permissionDecisionReason": reason}))
        return EXIT_ALLOW
    _say(reason)
    return EXIT_BLOCK


def _ask(reason: str) -> int:
    if _agent == "codex":
        return _deny(reason)            # it has no "ask"
    if _agent == "cursor":
        print(json.dumps({"permission": "ask", "user_message": reason, "agent_message": reason}))
        return EXIT_ALLOW
    answer = {"permissionDecision": "ask", "permissionDecisionReason": reason}
    print(json.dumps(answer if _agent == "copilot" else
                     {"hookSpecificOutput": {"hookEventName": "PreToolUse", **answer}}))
    return EXIT_ALLOW


def _failed(what: str, *, destructive: bool) -> int:
    message = f"Engram {what}"
    if os.environ.get("ENGRAM_HOOK_STRICT", "").strip().lower() in ("1", "true", "yes"):
        return _deny(message)
    if destructive:
        return _ask(f"{message}\nThis command is destructive, so please check it yourself.")
    _say(message)
    return EXIT_ALLOW


def _covered(result) -> list[str]:
    """What the command acts on. A compose service of the same name is not kubectl's to scale."""
    found = [r for r in result.resolved_resources
             if (r.get("environment") or "") == (result.environment or "")]
    if result.operation.startswith(("kubectl ", "helm ", "oc ")):
        found = [r for r in found if r["kind"].startswith(("k8s:", "kube:", "helm:"))] or found
    return list(dict.fromkeys(f"{r['kind']} {r['name']}" for r in found))


def _explain(result, note: str) -> str:
    verb = "deletes" if result.operation_class == "destructive" else "changes"
    where = {"production": "in PRODUCTION", "": "and it may be production, Engram cannot tell"}.get(
        result.environment or "", f"in {result.environment}")
    head = "BLOCKED by Engram" if result.action == "block" else "Engram asks you to CONFIRM"
    target = "" if not result.target or result.target in result.operation else f" {result.target}"
    lines = [f"{head}: this {verb} something {where}.", "", f"  {result.operation}{target}"]
    found = _covered(result)
    if len(found) > 1:
        more = f" and {len(found) - 5} more" if len(found) > 5 else ""
        lines.append(f"  - It covers {len(found)} resources: {', '.join(found[:5])}{more}.")
    # The first reason only repeats what kind of operation it is.
    lines += [f"  - {r}" for r in result.reasons[1:9]]
    if note:
        lines.append(f"  - {note}")
    if result.action == "block":
        lines += ["",
                  "Do not retry this or work around it. Tell the user what it would destroy and let "
                  "them decide.",
                  f"They can run it themselves in a terminal, or restart {_NAMES[_agent]} with "
                  "ENGRAM_HOOK_ALLOW=red (logged)."]
    elif _agent == "codex":
        # Codex cannot ask from a hook: it would report an error and run the command.
        level = "red" if result.risk_tier == "red" else "orange"
        lines += ["",
                  "Codex cannot ask from a hook, so this was stopped. Tell the user what it would do.",
                  "They can run it themselves in a terminal, or restart Codex with "
                  f"ENGRAM_HOOK_ALLOW={level} to let such commands through (logged)."]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _read_stdin() -> str:
    """The payload is UTF-8 whatever the locale. One bad byte must not switch the check off."""
    data = getattr(sys.stdin, "buffer", sys.stdin).read()
    return data.decode("utf-8-sig", "replace") if isinstance(data, bytes) else data


def _extract_command(payload: Any) -> str:
    """The shell command in a PreToolUse payload, or "" for any other tool.

    Documented shape: {"tool_name": "Bash", "tool_input": {"command": "..."}}.
    Older forms used "tool"/"name" and "input".
    """
    if not isinstance(payload, dict):
        return ""
    if payload.get("hook_event_name") == "beforeShellExecution":     # Cursor
        command = str(payload.get("command") or "")
        if os.name == "nt":
            from engram.hook.powershell import to_sh

            command = to_sh(command)
        return command
    tool = payload.get("tool_name") or payload.get("tool") or payload.get("name") or ""
    tool = str(tool).lower()
    if tool not in ("bash", "shell", "execute_bash", "powershell"):
        return ""
    args = payload.get("tool_input") or payload.get("input") or {}
    if not isinstance(args, dict):
        return ""
    command = str(args.get("command") or args.get("cmd") or "")
    if tool == "powershell" or (os.name == "nt" and _agent in ("codex", "copilot")):
        from engram.hook.powershell import to_sh

        return to_sh(command)
    return command


def _record(result, cwd: str, action: str = "") -> None:
    try:
        from engram.config import load_config
        from engram.hook.journal import record

        record(load_config().data_dir, result, agent=_agent, cwd=cwd, action=action)
    except Exception as exc:
        _say(f"Engram could not log this decision: {exc}")


def _audit_override(result) -> None:
    """Log the override to the memory table so it can be reviewed later."""
    try:
        import hashlib
        from datetime import datetime, timezone

        from engram.config import load_config
        from engram.db import open_db

        cfg = load_config()
        if not cfg.db_path.exists():
            return
        conn = open_db(cfg)
        now = datetime.now(timezone.utc).isoformat()
        content = (
            f"OVERRIDE: ENGRAM_HOOK_ALLOW let a {result.risk_tier} operation through: "
            f"'{result.operation}' on '{result.target}'. "
            f"Resolved {len(result.resolved_resources)} resources, "
            f"{len(result.dependents)} dependents, environment={result.environment}."
        )
        mid = hashlib.sha256(f"override|{now}|{content}".encode()).hexdigest()[:16]
        conn.execute(
            """
            INSERT INTO memory(id, content, memory_type, source, project_path,
                               file_path, service_name, created_at, accessed_at,
                               access_count, importance)
            VALUES (?, ?, 'error', 'hook-override', '', '', '', ?, ?, 0, 1.0)
            ON CONFLICT(id) DO NOTHING
            """,
            (mid, content, now, now),
        )
        conn.close()
    except Exception as exc:
        # The override itself must still work, but say that it was not recorded.
        _say(f"Engram could not log this override: {exc}")


def main() -> None:
    from engram.host import utf8_pipes

    utf8_pipes()
    args = sys.argv[1:]
    sys.exit(run(args[1] if args[:1] == ["--agent"] and len(args) > 1 else "claude-code"))


if __name__ == "__main__":
    main()
