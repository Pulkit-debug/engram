"""Write what Engram knows about a resource into its source file, and take it out again.

`engram label` adds `engram.io/*` labels to Kubernetes manifests and tags to Terraform
resources, so that an agent without Engram still sees the environment and risk tier.

Rules, because these are production files:
  * Source files only, never a live cluster or cloud account. Dry run by default.
  * Text is only inserted, never rewritten. Before a file is written, the result must
    parse to the same data plus our labels, and removing the labels again must give
    back the original byte for byte. If either fails, the file is skipped.
  * Nothing is guessed: whatever is skipped is reported with a reason.
  * `engram unlabel` finds the labels in the files themselves, so it still works after
    a rename, on a teammate's clone, or once the file has been edited further.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType

from engram.crawler import content_hash
from engram.db import transaction
from engram.graph import get_user_annotations
from engram.output import hcl_tags, yaml_labels
from engram.output.source_edit import (
    DASH_PREFIX, KEYS, LABEL_PREFIX, OUR_TAGS, CannotEdit, generated_or_template,
    not_ours_to_edit, read_source, replace_file,
)
from engram.output.tf_taggable import is_taggable
from engram.safety.blast_radius import tier_for_environment

ENGRAM_LABEL_PREFIX = LABEL_PREFIX
ENGRAM_LABEL_KEYS = tuple(LABEL_PREFIX + k for k in KEYS)

_BLAST_RADIUS = {"red": "critical", "orange": "elevated", "green": "low"}
_LEFTOVER = re.compile("|".join(sorted(map(re.escape, OUR_TAGS))))


@dataclass
class AnnotationOp:
    target_kind: str       # 'k8s' | 'terraform'
    target_path: str       # source file we'll edit
    target_id: str         # resource uid in graph
    labels: dict[str, str]
    rationale: str = ""
    identity: tuple[str, ...] = ()  # how the editor finds the resource in the file

    @property
    def name(self) -> str:
        return " ".join(p for p in self.identity[:2])


@dataclass
class AnnotationPlan:
    ops: list[AnnotationOp] = field(default_factory=list)
    skipped: list[tuple[str, str, str]] = field(default_factory=list)  # (kind, file, reason)

    def summary(self) -> dict[str, int]:
        by_target: dict[str, int] = {}
        for op in self.ops:
            by_target[op.target_kind] = by_target.get(op.target_kind, 0) + 1
        return by_target


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------

def _label_value(value: str) -> str:
    """Fit a value to the strictest rule set (GCP), or "" if it is not a plain value."""
    if "${" in value or "%{" in value:
        return ""
    return re.sub(r"[^a-z0-9_-]+", "-", value.lower())[:63].strip("-_")


def _labels_for(kind: str, environment: str, dependents: int) -> dict[str, str]:
    tier = tier_for_environment(environment)
    values = {
        "managed-by": "engram",
        "environment": environment,
        "risk-tier": tier,
        "blast-radius": _BLAST_RADIUS[tier],
    }
    if dependents:
        values["dependents"] = str(dependents)
    dashed = kind.startswith(("tf:google_", "tf:azurerm_"))
    prefix = DASH_PREFIX if dashed else LABEL_PREFIX
    return {prefix + k: v for k, v in values.items()}


def plan_annotations(
    conn: sqlite3.Connection,
    *,
    target_kind: str = "all",
    only_red: bool = False,
) -> AnnotationPlan:
    """Decide which resources get which labels. Reads the graph, not the files.

    Args:
        target_kind: 'k8s' | 'terraform' | 'all'
        only_red:    if True, only label production resources
    """
    plan = AnnotationPlan()
    wanted = {"k8s": ["k8s:%"], "terraform": ["tf:%"], "all": ["k8s:%", "tf:%"]}[target_kind]
    for pattern in wanted:
        rows = conn.execute(
            "SELECT uid, file_path, kind, name, namespace, environment FROM resource "
            "WHERE kind LIKE ? AND kind NOT LIKE 'tf:data:%' AND file_path NOT LIKE '%://%' "
            "ORDER BY file_path, kind, namespace, name, uid", (pattern,),
        ).fetchall()
        for row in rows:
            kind = row["kind"]
            if kind.startswith("tf:"):
                ok, reason = is_taggable(kind)
                if not ok:
                    plan.skipped.append((kind, row["file_path"], reason))
                    continue
            told = get_user_annotations(conn, row["uid"]).get("environment")
            env = _label_value(told or row["environment"] or "")
            if not env:
                # A "low risk" label on something nobody has classified would be a lie.
                plan.skipped.append((kind, row["file_path"], "environment unknown"))
                continue
            if only_red and tier_for_environment(env) != "red":
                continue
            dependents = conn.execute(
                "SELECT count(*) FROM edge WHERE dst_kind='resource' AND dst_id=? "
                "AND rel_type='DEPENDS_ON'", (row["uid"],),
            ).fetchone()[0]
            is_k8s = kind.startswith("k8s:")
            plan.ops.append(AnnotationOp(
                target_kind="k8s" if is_k8s else "terraform",
                target_path=row["file_path"],
                target_id=row["uid"],
                labels=_labels_for(kind, env, dependents),
                rationale=f"{kind} {row['name']} ({env}, tier={tier_for_environment(env)})",
                identity=(kind[4:], row["name"], row["namespace"]) if is_k8s
                else (kind[3:], row["name"]),
            ))
    return plan


# ---------------------------------------------------------------------------
# Label
# ---------------------------------------------------------------------------

def apply_plan(
    conn: sqlite3.Connection, plan: AnnotationPlan, *, dry_run: bool = True,
) -> dict:
    """Execute the plan. A dry run makes every check and stops before the write.

    Returns {dry_run, labelled: count, changed: [path], noop: [path], errors: [(path, why)],
    skipped: [(path, resource, why)], diffs: {path: (before, after)}}.
    """
    result = _new_result(dry_run)
    by_file: dict[str, list[AnnotationOp]] = {}
    for op in plan.ops:
        by_file.setdefault(op.target_path, []).append(op)

    for path, ops in by_file.items():
        try:
            before, after, refused = _labelled(conn, path, ops)
            for ident, why in refused.items():
                result["skipped"].append((path, " ".join(ident[:2]), why))
            done = [op for op in ops if op.identity not in refused]
            if after == before:
                if done:
                    result["noop"].append(path)
                continue
            if not dry_run:
                replace_file(Path(path), before.encode(), after.encode())
        except CannotEdit as exc:
            result["skipped"].append((path, "", str(exc)))
            continue
        except OSError as exc:
            result["errors"].append((path, f"{exc.strerror or exc}"))
            continue
        result["changed"].append(path)
        result["labelled"] += len(done)
        result["diffs"][path] = (before, after)
        if not dry_run:
            with transaction(conn):
                _note_new_content(conn, path, after)
                for op in done:
                    _record(conn, op)
    return result


def _new_result(dry_run: bool) -> dict:
    return {"dry_run": dry_run, "labelled": 0, "changed": [], "noop": [], "errors": [],
            "skipped": [], "diffs": {}}


def _editor(path: str) -> ModuleType:
    return hcl_tags if path.endswith((".tf", ".tofu")) else yaml_labels


def _labelled(
    conn: sqlite3.Connection, path: str, ops: list[AnnotationOp],
) -> tuple[str, str, dict[tuple[str, ...], str]]:
    """Return (text now, text with labels, {resource: why it was left out})."""
    fp = Path(path)
    if not fp.exists():
        raise CannotEdit("the file is gone; run `engram index` again")
    if why := not_ours_to_edit(fp):
        raise CannotEdit(why)
    raw, text = read_source(fp)
    if why := generated_or_template(text):
        raise CannotEdit(why)
    row = conn.execute("SELECT content_hash FROM file WHERE path = ?", (path,)).fetchone()
    if not row or row["content_hash"] != content_hash(raw, fp):
        raise CannotEdit("changed since it was indexed; run `engram index` again")

    editor = _editor(path)
    bare = editor.strip(text)
    wanted = {op.identity: op.labels for op in ops}
    after, refused = editor.insert(bare, wanted)
    applied = {k: v for k, v in wanted.items() if k not in refused}
    editor.check(bare, after, applied)
    if editor.strip(after) != bare:
        raise CannotEdit("the labels could not be removed again exactly")
    return text, after, refused


def _note_new_content(conn: sqlite3.Connection, path: str, text: str) -> None:
    """Our own edit must not count as "changed since it was indexed"."""
    raw = text.encode()
    conn.execute("UPDATE file SET content_hash = ?, size_bytes = ? WHERE path = ?",
                 (content_hash(raw, Path(path)), len(raw), path))


def _record(conn: sqlite3.Connection, op: AnnotationOp) -> None:
    conn.execute("DELETE FROM annotation WHERE target_kind = ? AND target_id = ?",
                 (op.target_kind, op.target_id))
    now = datetime.now(timezone.utc).isoformat()
    conn.executemany(
        "INSERT INTO annotation(target_kind, target_id, label_key, label_value, applied_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [(op.target_kind, op.target_id, k, v, now) for k, v in op.labels.items()],
    )


# ---------------------------------------------------------------------------
# Unlabel
# ---------------------------------------------------------------------------

def unlabel_all(conn: sqlite3.Connection, *, dry_run: bool = True) -> dict:
    """Remove the engram labels from every indexed file. Same result shape as apply_plan."""
    result = _new_result(dry_run)
    rows = conn.execute(
        "SELECT r.file_path AS path, max(a.id IS NOT NULL) AS recorded FROM resource r "
        "LEFT JOIN annotation a ON a.target_id = r.uid "
        "WHERE (r.kind LIKE 'k8s:%' OR r.kind LIKE 'tf:%') AND r.file_path NOT LIKE '%://%' "
        "GROUP BY r.file_path ORDER BY r.file_path"
    ).fetchall()

    for row in rows:
        path, fp = row["path"], Path(row["path"])
        if not fp.exists():
            if row["recorded"]:
                result["errors"].append((path, "no longer exists"))
            continue
        try:
            if not fp.is_symlink() and b"engram" not in fp.read_bytes():
                if row["recorded"]:
                    result["noop"].append(path)
                continue
            if fp.is_symlink():
                continue
            raw, before = read_source(fp)
            editor = _editor(path)
            after = editor.strip(before)
            editor.check(before, after, {})
            if after != before:
                if not dry_run:
                    replace_file(fp, raw, after.encode())
                    _note_new_content(conn, path, after)
                result["changed"].append(path)
                result["diffs"][path] = (before, after)
            elif row["recorded"]:
                result["noop"].append(path)
            if left := _LEFTOVER.search(after):
                line = after.count("\n", 0, left.start()) + 1
                result["skipped"].append(
                    (path, "", f"line {line} has `{left[0]}` where engram does not put it; "
                     "remove it by hand"))
        except CannotEdit as exc:
            result["skipped"].append((path, "", str(exc)))
        except OSError as exc:
            result["errors"].append((path, f"{exc.strerror or exc}"))

    if not dry_run:
        kept = [p for p, *_ in result["errors"] + result["skipped"]]
        marks = ",".join("?" * len(kept))
        conn.execute(
            f"DELETE FROM annotation WHERE target_id NOT IN "
            f"(SELECT uid FROM resource WHERE file_path IN ({marks}))", kept)
    return result
