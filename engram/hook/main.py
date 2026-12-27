"""Hook entrypoint — called by Claude Code's PreToolUse mechanism.

Reads the tool call from stdin, finds the infrastructure commands in it, asks
blast_radius about them, and answers in the form Claude Code acts on:

  allow   exit 0, no output. Claude Code's normal permission rules still apply.
  ask     exit 0, JSON on stdout with permissionDecision "ask": the user is
          prompted, with the reasons.
  deny    exit 2, reasons on stderr: the call is refused and Claude sees why.

Any other exit code is a "non-blocking error" to Claude Code: it runs the
command anyway. So this program must never answer with one.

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


def run() -> int:
    """Read stdin, classify, assess, answer. Returns the exit code."""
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

    from engram.hook.classifier import classify_all

    cwd = str(payload.get("cwd") or "")
    try:
        classes = {i.op_class for i in classify_all(command, cwd)}
    except Exception as exc:
        return _failed(f"could not read the command: {exc}", destructive=False)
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
        return EXIT_ALLOW

    text = _explain(result, note)
    if result.action == "block":
        _say(text)
        return EXIT_BLOCK
    return _ask(text)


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


def _ask(reason: str) -> int:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "ask",
        "permissionDecisionReason": reason,
    }}))
    return EXIT_ALLOW


def _failed(what: str, *, destructive: bool) -> int:
    message = f"Engram {what}"
    if os.environ.get("ENGRAM_HOOK_STRICT", "").strip().lower() in ("1", "true", "yes"):
        _say(message)
        return EXIT_BLOCK
    if destructive:
        return _ask(f"{message}\nThis command is destructive, so please check it yourself.")
    _say(message)
    return EXIT_ALLOW


def _explain(result, note: str) -> str:
    word = {"block": "BLOCK", "confirm": "CONFIRM"}[result.action]
    lines = [f"{word}  Engram blast-radius: tier={result.risk_tier}",
             f"  operation:   {result.operation}"]
    if result.target:
        lines.append(f"  target:      {result.target}")
    lines += [f"  environment: {result.environment or '(unknown)'}",
              f"  resources:   {len(result.resolved_resources)}",
              f"  dependents:  {len(result.dependents)}",
              "  reasons:"]
    lines += [f"    - {r}" for r in result.reasons[:8]]
    if note:
        lines.append(f"    - {note}")
    if result.action == "block":
        lines += ["",
                  "Do not retry this or work around it. Tell the user what it would destroy and let "
                  "them decide.",
                  "They can run it themselves in a terminal, or restart Claude Code with "
                  "ENGRAM_HOOK_ALLOW=red (logged)."]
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
    tool = payload.get("tool_name") or payload.get("tool") or payload.get("name") or ""
    tool = str(tool).lower()
    if tool not in ("bash", "shell", "execute_bash", "powershell"):
        return ""
    args = payload.get("tool_input") or payload.get("input") or {}
    if not isinstance(args, dict):
        return ""
    command = str(args.get("command") or args.get("cmd") or "")
    if tool == "powershell":
        from engram.hook.powershell import to_sh

        return to_sh(command)
    return command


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
    sys.exit(run())


if __name__ == "__main__":
    main()
