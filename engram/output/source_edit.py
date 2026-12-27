"""Reading and replacing the user's source files without ever damaging one.

`engram label` edits production manifests. Every check that decides whether a file
may be touched at all lives here; the format-specific edits are in yaml_labels.py
and hcl_tags.py. Anything unclear raises CannotEdit, and the reason is shown.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from engram.config import EngramError
from engram.extractors.helm_ext import chart_for_template

KEYS = ("blast-radius", "dependents", "environment", "managed-by", "risk-tier")
# Kubernetes labels and AWS tags take a prefixed name. GCP label keys allow no dots or
# slashes and Azure tag names no slashes, so those two get a dash.
LABEL_PREFIX = "engram.io/"
DASH_PREFIX = "engram-"
OUR_LABELS = frozenset(LABEL_PREFIX + k for k in KEYS)
OUR_TAGS = OUR_LABELS | {DASH_PREFIX + k for k in KEYS}


class CannotEdit(EngramError):
    """This file or resource cannot be edited with certainty. The message says why."""


_THIRD_PARTY_DIRS = frozenset({
    "vendor", "vendored", "third_party", "third-party", "node_modules",
    ".terraform", ".terragrunt-cache", ".git",
})
_TEST_DATA_DIRS = frozenset({"testdata", "__snapshots__"})
_GENERATED_COMMENT = re.compile(
    r"^\s*(?:(?:#|//|/\*).*(?:do not (?:manually )?edit|code generated|auto-?\s?generated|@generated)"
    r"|(?:#|//|/\*)\s*(?:this file (?:is|was) )?generated (?:by|from|with)\b"
    r"|# source: \S+/templates/)", re.IGNORECASE | re.MULTILINE)
_CONTROLLER_GEN = "controller-gen.kubebuilder.io/version:"
_TEMPLATE = re.compile(r"\{\{|\{%|<%|^\s*#@", re.MULTILINE)


def not_ours_to_edit(path: Path) -> str:
    """Why this path belongs to someone else, or "" if it is fine to edit."""
    root = next((p for p in path.parents if (p / ".git").exists()), None)
    dirs = path.parent.relative_to(root).parts if root else path.parent.parts
    if hit := _THIRD_PARTY_DIRS.intersection(dirs):
        return f"third-party code ({sorted(hit)[0]}/)"
    if hit := _TEST_DATA_DIRS.intersection(dirs):
        return f"test data ({sorted(hit)[0]}/)"
    if any(p.name == "charts" and (p.parent / "Chart.yaml").exists() for p in path.parents):
        return "bundled Helm subchart (charts/)"
    if chart_for_template(path):
        return "Helm template"
    if root and (root / ".git").is_file():
        try:
            if "/modules/" in (root / ".git").read_text(encoding="utf-8").replace("\\", "/"):
                return "inside a git submodule"
        except (OSError, UnicodeDecodeError):
            return "inside a git submodule"
    return ""


def generated_or_template(text: str) -> str:
    """Why this content must not be edited by hand, or ""."""
    if _TEMPLATE.search(text):
        return "contains template expressions"
    head = "\n".join(text.splitlines()[:40])
    if _GENERATED_COMMENT.search(head) or _CONTROLLER_GEN in text:
        return "generated file: the next run of its generator would drop the labels"
    return ""


def read_source(path: Path) -> tuple[bytes, str]:
    """Return the file's exact bytes and text, or refuse."""
    if path.is_symlink():
        raise CannotEdit("symlink: label the file it points to instead")
    try:
        raw = path.read_bytes()
        info = path.stat()
    except OSError as exc:
        raise CannotEdit(f"cannot read: {exc.strerror or exc}") from exc
    if info.st_nlink > 1:
        raise CannotEdit("hard-linked: another path shares this file")
    if not os.access(path, os.W_OK):
        raise CannotEdit("read-only file")
    try:
        return raw, raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CannotEdit("not UTF-8") from exc


def replace_file(path: Path, before: bytes, after: bytes) -> None:
    """Swap the content in one step, only if it still is `before`. Keeps the mode."""
    info = path.stat()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".engram-tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(after)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, info.st_mode & 0o7777)
        if hasattr(os, "chown") and (info.st_uid, info.st_gid) != (os.getuid(), os.getgid()):
            try:
                os.chown(tmp, info.st_uid, info.st_gid)
            except OSError as exc:
                raise CannotEdit("cannot keep the file's owner and group") from exc
        if path.read_bytes() != before:
            raise CannotEdit("the file changed while engram was working on it")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def eol_before(text: str, line_start: int) -> str:
    """The line ending in use just above `line_start`."""
    return "\r\n" if text[:line_start].endswith("\r\n") else "\n"


def line_start(text: str, pos: int) -> int:
    return text.rfind("\n", 0, pos) + 1


def line_end(text: str, pos: int) -> int:
    """The index just past the newline that ends the line holding `pos`."""
    nl = text.find("\n", pos)
    return len(text) if nl == -1 else nl + 1


def cut(text: str, spans: list[tuple[int, int]]) -> str:
    """Remove the spans, which may overlap."""
    out, at = [], 0
    for start, end in sorted(spans):
        out.append(text[at:max(at, start)])
        at = max(at, end)
    return "".join(out) + text[at:]
