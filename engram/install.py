"""Register the Engram MCP server with coding agents.

Targets: claude-code, cursor, cline (VS Code), cline-cli, codex. Each keeps its
servers in a file that holds other settings too, often secrets, so only the
`engram` entry is edited, as text: formatting, comments, line endings and a BOM
survive, and uninstalling puts the file back the way it was. Every edit is parsed
again before it is written, and refused if anything but that entry changed.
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

_BOM = "\ufeff"


@dataclass
class TargetSpec:
    name: str
    config_path: Path
    key: str                      # the setting that holds the servers
    evidence: tuple[Path, ...]    # any of these existing means the client is installed
    command: str = ""             # or this being on PATH
    typed: bool = False           # entries carry "type": "stdio"

    def found(self) -> bool:
        return any(p.exists() for p in self.evidence) or \
            bool(self.command and shutil.which(self.command))


class _Refused(Exception):
    """The config file cannot be edited safely. It has not been touched."""


def _home() -> Path:
    return Path.home()


def _env_dir(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value).expanduser() if value else default


def _resolve_paths() -> dict[str, TargetSpec]:
    """Where each client reads its user-level servers on this OS."""
    home = _home()
    system = platform.system()
    if system == "Darwin":
        vscode_user = home / "Library/Application Support/Code/User"
    elif system == "Windows":
        vscode_user = home / "AppData/Roaming/Code/User"
    else:
        vscode_user = home / ".config/Code/User"
    cline = vscode_user / "globalStorage/saoudrizwan.claude-dev"

    claude_dir = _env_dir("CLAUDE_CONFIG_DIR", home / ".claude")
    # Claude Code does not read ~/.claude/mcp.json.
    claude_json = (claude_dir if os.environ.get("CLAUDE_CONFIG_DIR") else home) / ".claude.json"
    codex_dir = _env_dir("CODEX_HOME", home / ".codex")
    cline_cli = _env_dir("CLINE_MCP_SETTINGS_PATH",
                         home / ".cline/data/settings/cline_mcp_settings.json")
    specs = (
        TargetSpec("claude-code", claude_json, "mcpServers", (claude_json, claude_dir), "claude", True),
        TargetSpec("cursor", home / ".cursor/mcp.json", "mcpServers", (home / ".cursor",),
                   "cursor", True),
        TargetSpec("cline", cline / "settings/cline_mcp_settings.json", "mcpServers", (cline,)),
        TargetSpec("cline-cli", cline_cli, "mcpServers", (cline_cli, home / ".cline"), "cline"),
        TargetSpec("codex", codex_dir / "config.toml", "mcp_servers", (codex_dir,), "codex"),
    )
    return {s.name: s for s in specs}


# ---------------------------------------------------------------------------
# What to register.
# ---------------------------------------------------------------------------

def own_script(name: str) -> str:
    """The path of one of our commands in the installation that is running now, or "".

    The PATH entry is preferred because upgrades keep it stable, but only if it is this
    installation: an older engram that comes first on PATH must not be the one wired up.
    """
    folder = Path(sys.executable).parent
    own = folder / name
    if os.name == "nt":
        # In a venv python.exe sits in Scripts itself; a system-wide one sits a level above it.
        own = next((p for p in (folder / f"{name}.exe", folder / "Scripts" / f"{name}.exe")
                    if p.exists()), own)
    on_path = shutil.which(name)
    if own.exists():
        return on_path if on_path and os.path.samefile(on_path, own) else str(own)
    return ""


def _engram_entry() -> dict[str, Any]:
    """How to start the server of the installation that is running now."""
    script = own_script("engram-mcp")
    if script:
        return {"command": script, "args": []}
    return {"command": sys.executable, "args": ["-m", "engram.mcp_server"]}


def install(target: str, *, dry_run: bool = False) -> dict[str, Any]:
    """Idempotently register the server with one client.

    Returns {target, config_path, action: created|updated|unchanged, dry_run, entry}
    or {target, error}. Keys the user added to the entry, such as `env`, are kept.
    """
    targets = _resolve_paths()
    if target not in targets:
        return {"target": target, "error": f"unknown target '{target}'. Known: {', '.join(targets)}"}
    spec = targets[target]
    entry = _engram_entry()
    found = spec.found()
    if spec.typed:
        entry = {"type": "stdio", **entry}
    try:
        text = _read(spec.config_path)
        servers = _servers(spec, text)
        existing = servers.get("engram")
        merged = {**existing, **entry} if isinstance(existing, dict) else entry
        action = "unchanged" if merged == existing else "updated" if existing else "created"
        if action != "unchanged":
            edit = _toml_with if spec.name == "codex" else _json_with
            new = edit(text, spec.key, merged, existing)
            _check(spec, text, new, merged)
            if not dry_run:
                _write_atomic(spec.config_path, new)
    except (_Refused, OSError) as exc:
        return {"target": target, "error": str(exc)}
    result = {"target": target, "config_path": str(spec.config_path), "action": action,
              "dry_run": dry_run, "entry": merged}
    if not found:
        result["note"] = "this client does not seem to be installed"
    return result


def install_all(*, dry_run: bool = False) -> list[dict[str, Any]]:
    """Register with every client that is present; report the others as skipped."""
    return [install(name, dry_run=dry_run) if spec.found() else
            {"target": name, "config_path": str(spec.config_path), "action": "skipped",
             "dry_run": dry_run, "note": "not installed"}
            for name, spec in _resolve_paths().items()]


def uninstall(target: str) -> dict[str, Any]:
    """Remove the engram entry from a client's config. Everything else stays."""
    targets = _resolve_paths()
    if target not in targets:
        return {"target": target, "error": f"unknown target '{target}'. Known: {', '.join(targets)}"}
    spec = targets[target]
    result = {"target": target, "config_path": str(spec.config_path), "action": "noop"}
    try:
        text = _read(spec.config_path)
        if "engram" not in _servers(spec, text):
            return result
        new = (_toml_without if spec.name == "codex" else _json_without)(text, spec.key)
        _check(spec, text, new, None)
        _write_atomic(spec.config_path, new)
    except (_Refused, OSError) as exc:
        return {"target": target, "error": str(exc)}
    return {**result, "action": "removed"}


# ---------------------------------------------------------------------------
# Files.
# ---------------------------------------------------------------------------

def _read(path: Path) -> str:
    """The file exactly as it is, BOM and line endings included. "" if there is none."""
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return ""
    except UnicodeDecodeError as exc:
        raise _Refused(f"{path} is not UTF-8 text; left unchanged") from exc


def _write_atomic(path: Path, text: str) -> None:
    """Replace the file in one step and keep its permissions."""
    # Dotfiles are often symlinks into a repo: replace what the link points at.
    path = Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(text.encode("utf-8"))
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _parse(spec: TargetSpec, text: str) -> dict[str, Any]:
    text = text.removeprefix(_BOM)
    if not text.strip():
        return {}
    kind = "TOML" if spec.name == "codex" else "JSON"
    try:
        data = tomllib.loads(text) if kind == "TOML" else json.loads(text)
    except ValueError as exc:  # both decoders' errors are ValueErrors
        raise _Refused(f"{spec.config_path} is not valid {kind} ({exc}); left unchanged") from exc
    if not isinstance(data, dict):
        raise _Refused(f"{spec.config_path} does not hold a {kind} object; left unchanged")
    return data


def _servers(spec: TargetSpec, text: str) -> dict[str, Any]:
    servers = _parse(spec, text).get(spec.key, {})
    if not isinstance(servers, dict):
        raise _Refused(f"`{spec.key}` in {spec.config_path} is not an object; left unchanged")
    return servers


def _check(spec: TargetSpec, before: str, after: str, entry: dict[str, Any] | None) -> None:
    """Parse the edited text and make sure that only our entry differs."""
    def rest(data: dict[str, Any]) -> dict[str, Any]:
        servers = {k: v for k, v in data.get(spec.key, {}).items() if k != "engram"}
        return {**{k: v for k, v in data.items() if k != spec.key}, "servers": servers}

    try:
        old, new = _parse(spec, before), _parse(spec, after)
        good = rest(old) == rest(new) and new.get(spec.key, {}).get("engram") == entry
    except _Refused:
        good = False
    if not good:
        raise _Refused(f"{spec.config_path} is laid out in a way Engram cannot edit safely; "
                       "left unchanged. Edit the `engram` entry by hand.")


# ---------------------------------------------------------------------------
# JSON edits.
# ---------------------------------------------------------------------------

_SPACE = re.compile(r"[ \t\r\n]*")


def _members(text: str, start: int) -> tuple[list[tuple[str, int, int, int]], int]:
    """The members of the object whose '{' is at `start`, as (key, key start, value
    start, value end), and the position of its '}'."""
    decode = json.JSONDecoder().raw_decode
    members = []
    at = _SPACE.match(text, start + 1).end()
    while text[at] != "}":
        key, end = decode(text, at)
        value = _SPACE.match(text, _SPACE.match(text, end).end() + 1).end()
        _, end = decode(text, value)
        members.append((key, at, value, end))
        at = _SPACE.match(text, end).end()
        if text[at] == ",":
            at = _SPACE.match(text, at + 1).end()
    return members, at


def _json_style(text: str) -> tuple[str, str]:
    """(newline, one level of indentation) used by the file."""
    newline = "\r\n" if "\r\n" in text else "\n"
    m = re.search(r"\{\r?\n([ \t]+)\"", text)
    return newline, m[1] if m else "  "


def _json_set(text: str, start: int, depth: int, key: str, value: Any) -> str:
    """Set one member of the object at `start`; `depth` is that object's nesting level."""
    newline, indent = _json_style(text)
    pad = indent * (depth + 1)
    dumped = json.dumps(value, indent=indent, ensure_ascii=False).replace("\n", newline + pad)
    members, close = _members(text, start)
    for name, _, value_start, value_end in members:
        if name == key:
            return text[:value_start] + dumped + text[value_end:]
    line = f"{newline}{pad}{json.dumps(key)}: {dumped}"
    if members:
        end = members[-1][3]
        return f"{text[:end]},{line}{text[end:]}"
    return f"{text[:start + 1]}{line}{newline}{indent * depth}{text[close:]}"


def _json_del(text: str, start: int, key: str) -> str:
    members, close = _members(text, start)
    i = next(i for i, m in enumerate(members) if m[0] == key)
    if len(members) == 1:
        return text[:start + 1] + text[close:]
    if i == 0:
        return text[:members[0][1]] + text[members[1][1]:]
    return text[:members[i - 1][3]] + text[members[i][3]:]


def _json_with(text: str, key: str, entry: dict[str, Any], existing: Any) -> str:
    if not text.removeprefix(_BOM).strip():
        return text + json.dumps({key: {"engram": entry}}, indent=2, ensure_ascii=False) + "\n"
    root = text.index("{")
    for name, _, start, _ in _members(text, root)[0]:
        if name == key:
            return _json_set(text, start, 1, "engram", entry)
    return _json_set(text, root, 0, key, {"engram": entry})


def _json_without(text: str, key: str) -> str:
    root = text.index("{")
    members, _ = _members(text, root)
    start = next(m[2] for m in members if m[0] == key)
    text = _json_del(text, start, "engram")
    # install() appends the servers key when there is none, so an empty one in last
    # place is ours to take away again.
    if members[-1][0] == key and not _members(text, start)[0]:
        text = _json_del(text, root, key)
    return text


# ---------------------------------------------------------------------------
# TOML edits (Codex).
# ---------------------------------------------------------------------------

_ENGRAM_HEADER = re.compile(
    r"""^[ \t]*\[[ \t]*mcp_servers[ \t]*\.[ \t]*(?:engram|"engram"|'engram')[ \t]*(?P<sub>\.[^\]]*)?\]""")
_HEADER = re.compile(r"^[ \t]*\[")


def _toml_blocks(text: str) -> list[tuple[int, int, bool]]:
    """(start, end, is a sub-table) of each [mcp_servers.engram] table.

    Comments and blank lines above the next header belong to that header.
    """
    lines = text.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    blocks = []
    i = 0
    while i < len(lines):
        header = _ENGRAM_HEADER.match(lines[i].removeprefix(_BOM))
        first = i
        i += 1
        if not header:
            continue
        while i < len(lines) and not _HEADER.match(lines[i]):
            i += 1
        last = i
        while last > first + 1 and (not lines[last - 1].strip() or lines[last - 1].lstrip()[0] == "#"):
            last -= 1
        blocks.append((offsets[first], offsets[last], bool(header["sub"])))
    return blocks


def _toml_with(text: str, key: str, entry: dict[str, Any], existing: Any) -> str:
    newline = "\r\n" if "\r\n" in text else "\n"
    # Basic strings escape like JSON, except that TOML has no surrogate pairs.
    ours = {"command": json.dumps(entry["command"], ensure_ascii=False),
            "args": json.dumps(entry["args"], ensure_ascii=False)}
    main = next((b for b in _toml_blocks(text) if not b[2]), None)
    if main is None:
        gap = "" if not text.removeprefix(_BOM) else newline if text.endswith("\n") else newline * 2
        return f"{text}{gap}[{key}.engram]{newline}" + "".join(
            f"{k} = {v}{newline}" for k, v in ours.items())
    block = text[main[0]:main[1]]
    for k, v in ours.items():
        line = re.compile(rf"(?m)^[ \t]*{k}[ \t]*=[ \t]*(?:\[[^\]]*\]|[^\r\n]*)")
        if line.search(block):
            block = line.sub(lambda _m, k=k, v=v: f"{k} = {v}", block, count=1)
        else:
            head, end, tail = block.partition("\n")
            block = f"{head}{end or newline}{k} = {v}{newline}{tail}"
    return text[:main[0]] + block + text[main[1]:]


def _toml_without(text: str, key: str) -> str:
    for start, end, _ in reversed(_toml_blocks(text)):
        before, after = text[:start], text[end:]
        # One blank line separated the table from what came before; it goes too.
        if not before.removeprefix(_BOM).strip():
            after = after.lstrip("\r\n")
        elif not after.strip() or after[0] in "\r\n":
            before = re.sub(r"(\r?\n)\r?\n\Z", r"\1", before)
        text = before + after
    return text
