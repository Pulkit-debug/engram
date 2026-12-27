"""The infrastructure section Engram writes into AGENTS.md, CLAUDE.md or INFRA.md.

For agents that have no MCP server: a short, reviewable summary in the repo itself.

  * Only the text between `<!-- engram:auto-generated -->` and `<!-- engram:end -->` is
    Engram's. Everything else in the file is kept byte for byte, and a file whose
    markers are damaged is refused rather than repaired.
  * The section covers the directory the file is in, with relative paths. Nothing about
    other repos on this machine ends up in a file that may be committed.
  * Its text depends only on the index, so writing it twice changes nothing.
  * An HMAC of the section is kept in the local database, keyed with a random key from
    the data directory. It detects edits made after Engram wrote the section; it cannot
    protect against someone who can read that directory.
"""

from __future__ import annotations

import difflib
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from engram.config import EngramError
from engram.output.source_edit import replace_file
from engram.redact import redact_text
from engram.safety.blast_radius import tier_for_environment

if TYPE_CHECKING:
    from engram.config import Config


ENGRAM_START = "<!-- engram:auto-generated -->"
ENGRAM_END = "<!-- engram:end -->"
_LEGACY_META = re.compile(r"\A<!-- engram:meta .*-->\n")

_REPO_URL = "https://github.com/Pulkit-debug/engram"
_REEMIT = "run `engram emit-agents-md` to write it again"
_MAX_ROWS = 25


# ---------------------------------------------------------------------------
# Signing
# ---------------------------------------------------------------------------

def _signing_key(config: "Config") -> bytes:
    """The configured key, or a random one made on first use and readable only by its owner."""
    if config.signing_key:
        return config.signing_key.encode("utf-8", errors="replace")
    path = config.data_dir / "signing.key"
    if not path.exists():
        _create_key(path)
    if os.name == "posix" and path.stat().st_mode & 0o077:
        path.chmod(0o600)
    key = path.read_text(encoding="ascii", errors="replace").strip()
    if len(key) < 32:
        raise EngramError(f"{path} is damaged. Delete it, then {_REEMIT}.")
    return key.encode()


def _create_key(path: Path) -> None:
    # Written in full under another name first, so a second process never reads half a key.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".signing.")  # mkstemp makes it 0600
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(secrets.token_hex(32) + "\n")
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass
        except OSError:  # no hard links on this file system
            if not path.exists():
                os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def sign_section(content: str, config: "Config") -> str:
    """Return `<key id>:<HMAC-SHA256>`. Line endings and surrounding newlines don't count."""
    key = _signing_key(config)
    mac = hmac.new(key, _normalize(content).encode("utf-8", errors="replace"), hashlib.sha256)
    return f"{_key_id(key)}:{mac.hexdigest()}"


def verify_section(content: str, signature: str, config: "Config") -> bool:
    return hmac.compare_digest(sign_section(content, config).encode(), signature.encode())


def _key_id(key: bytes) -> str:
    return hashlib.sha256(b"engram key id" + key).hexdigest()[:8]


def _normalize(section: str) -> str:
    # git may check the file out with CRLF. Versions before 0.5 put a meta line on top.
    section = section.replace("\r\n", "\n").lstrip("\n")
    return _LEGACY_META.sub("", section).strip("\n")


def _content_hash(section: str) -> str:
    text = _normalize(section) + "\n"
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:32]


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

# Named here, not acted on by a destroy or a delete.
_NOT_DESTROYABLE = ("tf:data:", "yaml:", "gha:", "gitlab-ci:", "jenkins:", "make:", "shell:",
                    "docker:image", "env:", "helm:values")
_FORMATS = {
    "k8s": "Kubernetes", "tf": "Terraform", "helm": "Helm", "compose": "Compose",
    "docker": "Docker", "cfn": "CloudFormation", "gha": "GitHub Actions", "jenkins": "Jenkins",
    "gitlab-ci": "GitLab CI", "env": "env",
}


def _name(value: str) -> str:
    """A name as one harmless token.

    Names come from files in the repo, and an agent reads the result. Without spaces,
    backticks, pipes or angle brackets a name can neither end the code span or the
    marker comment, nor read like an instruction.
    """
    return re.sub(r"[^\w.\-/:@]+", "_", redact_text(value or ""))[:80].strip("_") or "_"


def _path(value: str) -> str:
    """Like _name, but keeps what real paths contain: single spaces and brackets."""
    return re.sub(r"[^\w.\-/:@\[\]()+,=#~& ]+|  +", "_", value.replace("\\", "/"))[:200]


def _scope(target_path: Path) -> list[str]:
    """The directories the section may cover, best first, each as typed and as resolved."""
    here = Path(os.path.abspath(target_path)).parent
    root = next((p for p in (here, *here.parents) if (p / ".git").exists()), here)
    return list(dict.fromkeys(
        str(p) for d in (here, root) for p in (d, Path(os.path.realpath(d)))))


def _inside(conn: sqlite3.Connection, table: str, column: str, root: str) -> list[sqlite3.Row]:
    base = root.rstrip("/\\")
    return conn.execute(
        f"SELECT * FROM {table} WHERE substr({column}, 1, ?) IN (?, ?)",
        (len(base) + 1, base + "/", base + "\\")).fetchall()


def render_agents_md_section(conn: sqlite3.Connection, target_path: Path) -> str:
    """Render the section for a file at `target_path`. Raises if nothing there is indexed."""
    for root in _scope(target_path):
        if _inside(conn, "file", "path", root):
            break
    else:
        root = _scope(target_path)[-1]
        raise EngramError(f"Nothing under {root} is indexed. Run `engram index --path {root}` "
                          "first.")
    cut = len(root.rstrip("/\\")) + 1
    told = dict(conn.execute(
        "SELECT target_uid, value FROM annotation_user WHERE key = 'environment'").fetchall())
    resources = sorted(
        ({"kind": r["kind"], "name": r["name"], "namespace": r["namespace"],
          "file": r["file_path"][cut:].replace("\\", "/"),
          "env": told.get(r["uid"]) or r["environment"]}
         for r in _inside(conn, "resource", "file_path", root)),
        key=lambda r: (r["file"], r["kind"], r["namespace"], r["name"]))
    acts_on = [r for r in resources if not r["kind"].startswith(_NOT_DESTROYABLE)]
    production = [r for r in acts_on if tier_for_environment(r["env"]) == "red"]
    unknown = sum(1 for r in acts_on if not r["env"])

    out = [
        "## Infrastructure overview",
        "",
        f"Written by [Engram]({_REPO_URL}) from the files in this directory. It replaces this "
        "section when it runs again; text outside the engram markers is never changed.",
        "",
        "### Production",
        "",
        "Before you delete, destroy or scale anything, run `engram assess \"<the command>\"` or "
        "call the `blast_radius` MCP tool. If neither is available, ask a person.",
        "",
    ]
    if production:
        out += ["| Resource | Namespace | File |", "|---|---|---|"]
        out += [f"| `{_name(r['kind'])}` `{_name(r['name'])}` | "
                f"{'`' + _name(r['namespace']) + '`' if r['namespace'] else ''} | "
                f"`{_path(r['file'])}` |" for r in production[:_MAX_ROWS]]
        if len(production) > _MAX_ROWS:
            out.append(f"\n{len(production) - _MAX_ROWS} more are not listed here.")
    else:
        out.append("No resource here is known to be production.")
    if unknown:
        out.append(f"\n{unknown} of {len(acts_on)} resources have no known environment. Treat "
                   "them as production until someone says otherwise.")
    out.append("")

    where: dict[str, Counter[str]] = {}
    for r in resources:
        if fmt := _FORMATS.get(r["kind"].split(":", 1)[0]):
            folder = r["file"].rpartition("/")[0] or "."
            where.setdefault(folder, Counter())[fmt] += 1
    if where:
        out += ["### Where things are", ""]
        shown = sorted(where, key=lambda d: (-sum(where[d].values()), d))[:_MAX_ROWS]
        out += [f"- `{_path(d)}`: " + ", ".join(
                    f"{n} {fmt}" for fmt, n in sorted(where[d].items())) for d in sorted(shown)]
        if len(where) > len(shown):
            out.append(f"- and {len(where) - len(shown)} more directories")
        out.append("")

    kinds: dict[str, set[str]] = {}
    for r in acts_on:
        kinds.setdefault(r["name"], set()).add(r["kind"])
    services = sorted((n for n, k in kinds.items()
                       if n and len({x.split(":", 1)[0] for x in k}) >= 2),
                      key=lambda n: (-len(kinds[n]), n))[:10]
    if services:
        out += ["### Defined in more than one format", "",
                "A change to one of these usually needs a matching change in the others.", ""]
        out += [f"- `{_name(n)}`: " + ", ".join(f"`{_name(k)}`" for k in sorted(kinds[n]))
                for n in services]
        out.append("")

    env_files: dict[str, set[str]] = {}
    for e in _inside(conn, "entity", "file_path", root):
        if e["entity_type"] in ("env_var", "env_ref", "env_def", "env_use"):
            env_files.setdefault(e["name"], set()).add(e["file_path"])
    env_shared = sorted((n for n, f in env_files.items() if len(f) >= 2),
                        key=lambda n: (-len(env_files[n]), n))[:15]
    if env_shared:
        out += ["### Environment variables used in several files", "",
                ", ".join(f"`{_name(n)}` ({len(env_files[n])})" for n in env_shared), ""]
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Reading and writing the file
# ---------------------------------------------------------------------------

class _Broken(Exception):
    """The markers do not delimit exactly one section."""


def _find_section(text: str) -> tuple[int, int] | None:
    """(start, end) of the section including its markers, or None if there is none.

    Only a marker alone on its line counts, so a sentence about the markers is just text.
    """
    found: list[tuple[str, int, int, int]] = []
    at = 0
    for number, line in enumerate(text.splitlines(keepends=True), 1):
        if (bare := line.strip().lstrip("\ufeff")) in (ENGRAM_START, ENGRAM_END):
            start = at + line.index(bare)
            found.append((bare, number, start, start + len(bare)))
        at += len(line)
    if not found:
        return None
    if [f[0] for f in found] == [ENGRAM_START, ENGRAM_END]:
        return found[0][2], found[1][3]
    lines = ", ".join(f"{'start' if f[0] == ENGRAM_START else 'end'} on line {f[1]}"
                      for f in found)
    raise _Broken(f"expected one start and one end marker, found {lines}")


def _body(text: str, section: tuple[int, int]) -> str:
    return _normalize(text[section[0] + len(ENGRAM_START):section[1] - len(ENGRAM_END)])


def _read(path: Path) -> tuple[bytes, str]:
    raw = path.read_bytes()
    try:
        return raw, raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EngramError(f"{path} is not UTF-8, so Engram will not edit it.") from exc


def _record(conn: sqlite3.Connection, path: Path) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM emission WHERE path = ?", (str(path),)).fetchone()


def upsert_agents_md(
    conn: sqlite3.Connection,
    config: "Config",
    target_path: Path,
    *,
    force: bool = False,
) -> dict:
    """Write or update the section in `target_path`.

    Returns {action, path, signature} where action is created, updated or unchanged, or
    {action, path, reason} for tampered (the section was edited; `force` overwrites it)
    and malformed (damaged markers; never overwritten).
    """
    section = render_agents_md_section(conn, target_path)
    path = target_path.resolve()  # CLAUDE.md is often a symlink to AGENTS.md
    raw, text = _read(path) if path.exists() else (None, "")
    try:
        found = _find_section(text)
    except _Broken as exc:
        return {"action": "malformed", "path": str(path),
                "reason": f"{exc}. Fix the markers by hand, or delete them to start over"}

    record = _record(conn, path)
    if found and record and not force:
        on_disk = _content_hash(_body(text, found))
        if on_disk not in (record["content_hash"], _content_hash(section)):
            return {"action": "tampered", "path": str(path),
                    "reason": "the engram section was edited after Engram wrote it"}

    eol = "\r\n" if "\r\n" in text else "\n"
    block = f"{ENGRAM_START}\n{section}{ENGRAM_END}".replace("\n", eol)
    if found:
        new = text[:found[0]] + block + text[found[1]:]
    else:
        gap = "" if not text else eol if text.endswith("\n") else eol * 2
        new = text + gap + block + eol

    if raw is None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "xb") as f:
            f.write(new.encode())
    elif new != text:
        if not os.access(path, os.W_OK):
            raise PermissionError(13, "Permission denied", str(path))
        replace_file(path, raw, new.encode())

    signature = sign_section(section, config)
    conn.execute(
        """
        INSERT INTO emission(path, kind, content_hash, signature, emitted_at, scope)
        VALUES (?, ?, ?, ?, ?, '{}')
        ON CONFLICT(path) DO UPDATE SET
            kind=excluded.kind, content_hash=excluded.content_hash,
            signature=excluded.signature, emitted_at=excluded.emitted_at
        """,
        (str(path), _guess_kind(path), _content_hash(section), signature,
         datetime.now(timezone.utc).isoformat()),
    )
    action = "created" if raw is None else "updated" if new != text else "unchanged"
    return {"action": action, "path": str(path), "signature": signature}


def verify_emission(conn: sqlite3.Connection, config: "Config", target_path: Path) -> dict:
    """Is the section on disk the one Engram wrote? Returns {status, reason, path, ...}.

    status: verified      the signature matches
            tampered      it was edited or removed after Engram wrote it
            unverifiable  there is nothing to check it against; `reason` says what to do
    """
    path = target_path.resolve()
    record = _record(conn, path)
    out = {"path": str(path), "kind": record["kind"] if record else None,
           "emitted_at": record["emitted_at"] if record else None}

    def answer(status: str, reason: str) -> dict:
        return {"status": status, "reason": reason, **out}

    if not path.exists():
        return answer("unverifiable", "the file does not exist")
    if record is None:
        return answer("unverifiable", "this machine has no record of writing it; " + _REEMIT)
    if ":" not in record["signature"]:
        return answer("unverifiable", "it was signed by an older version of Engram; " + _REEMIT)
    if record["signature"].split(":")[0] != _key_id(_signing_key(config)):
        return answer("unverifiable", "it was signed with a different key; " + _REEMIT)
    try:
        text = _read(path)[1]
        found = _find_section(text)
    except (_Broken, EngramError) as exc:
        return answer("tampered", str(exc))
    if not found:
        return answer("tampered", "the engram section was removed")
    if not verify_section(_body(text, found), record["signature"], config):
        return answer("tampered", "the engram section was edited after Engram wrote it")
    return answer("verified", "the engram section is exactly what Engram wrote")


def detect_drift(conn: sqlite3.Connection, config: "Config", target_path: Path) -> dict:
    """Compare the section on disk with what Engram would write now.

    status is current, drift, or, when there is nothing to compare: missing, malformed.
    """
    path = target_path.resolve()
    out: dict = {"drift": True, "path": str(path)}
    if not path.exists():
        return {**out, "status": "missing", "reason": "file does not exist"}
    text = _read(path)[1]
    try:
        found = _find_section(text)
    except _Broken as exc:
        return {**out, "status": "malformed", "reason": str(exc)}
    if not found:
        return {**out, "status": "missing", "reason": "no engram section present"}
    on_disk = _body(text, found)
    current = _normalize(render_agents_md_section(conn, target_path))
    out |= {"on_disk_signature": sign_section(on_disk, config),
            "current_signature": sign_section(current, config)}
    if on_disk == current:
        return {**out, "drift": False, "status": "current"}
    record = _record(conn, path)
    edited = record and record["content_hash"] != _content_hash(on_disk)
    return {**out, "status": "drift",
            "reason": "the section was edited by hand" if edited
            else "the infrastructure changed since the section was written"}


def render_drift_diff(conn: sqlite3.Connection, target_path: Path) -> str:
    """Unified diff from the section on disk to the one Engram would write now."""
    text = _read(target_path.resolve())[1]
    found = _find_section(text)
    on_disk = _body(text, found) if found else ""
    current = _normalize(render_agents_md_section(conn, target_path))
    return "\n".join(difflib.unified_diff(
        on_disk.split("\n"), current.split("\n"),
        fromfile="on disk", tofile="from the index", n=2, lineterm=""))


def _guess_kind(target_path: Path) -> str:
    return {"agents.md": "agents-md", "claude.md": "claude-md",
            "infra.md": "infra-md"}.get(target_path.name.lower(), "engram-md")
