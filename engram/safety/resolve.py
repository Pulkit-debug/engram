"""Find the graph resources a command's target refers to.

People and agents name the same database as `payments-prod`,
`aws_db_instance.main`, `module.db.aws_db_instance.main[0]`, an ARN, or the file
that declares it. Each form is tried from most to least specific, and the first
that matches wins. An empty target matches nothing.
"""

from __future__ import annotations

import os
import re
import sqlite3
from typing import Any, Iterable

from engram.graph import _inflate, find_resources_for_service, like_escape
from engram.host import local_path

_TF_ADDRESS = re.compile(r"^(?:module\.[\w\-]+(?:\[[^\]]*\])?\.)*(?:data\.)?"
                         r"(?P<type>[a-z][a-z0-9]*_[\w]+)\.(?P<name>[\w\-]+)(?:\[.*\])?$")
_TF_MODULE = re.compile(r"^(?:.*\.)?module\.(?P<name>[\w\-]+)(?:\[[^\]]*\])?$")

# Which resource kinds each CLI acts on. Names repeat across formats, and the one
# that matters is the one this tool can touch.
_FAMILIES: dict[str, tuple[str, ...]] = {
    "terraform": ("tf:",), "tofu": ("tf:",), "terragrunt": ("tf:",),
    "kubectl": ("k8s:", "helm:"), "helm": ("k8s:", "helm:"), "helmfile": ("k8s:", "helm:"),
    "docker": ("compose:", "docker:"), "podman": ("compose:", "docker:"),
    "nerdctl": ("compose:", "docker:"),
    "aws": ("aws:", "tf:aws_", "cfn:", "cloudformation:"),
    "gcloud": ("gcp:", "tf:google_"), "gsutil": ("gcp:", "tf:google_"), "bq": ("gcp:", "tf:google_"),
    "az": ("azure:", "tf:azurerm_"), "azure": ("azure:", "tf:azurerm_"),
}
_CLOUD_IDS = ("native_id", "arn", "id", "endpoint", "dns_name", "queue_url", "zone_id", "key_id",
              "self_link", "domain_name")
# `docker rm payments` acts on a local container, whatever else is called "payments".
_LOCAL_TOOLS = frozenset({"docker", "podman", "nerdctl"})


def in_family(kind: str, tool: str) -> bool:
    prefixes = _FAMILIES.get(tool)
    return prefixes is None or kind.startswith(prefixes)


def _rows(conn: sqlite3.Connection, where: str, args: Iterable[Any]) -> list[dict[str, Any]]:
    rows = conn.execute(
        f"SELECT * FROM resource WHERE {where} ORDER BY kind, name, file_path", tuple(args),
    ).fetchall()
    return [_inflate(r) for r in rows]


def _by_path(conn: sqlite3.Connection, path: str) -> list[dict[str, Any]]:
    """Resources declared in a file, or in any file below a directory."""
    p = path.rstrip("/\\") or path
    prefixes = {p.rstrip("/") + "/", p.rstrip("\\") + "\\"}
    clauses = " OR ".join("substr(file_path, 1, ?) = ?" for _ in prefixes)
    args: list[Any] = [p]
    for prefix in prefixes:
        args += [len(prefix), prefix]
    return _rows(conn, f"file_path = ? OR {clauses}", args)


def resources_at(conn: sqlite3.Connection, path: str) -> list[dict[str, Any]]:
    """Like _by_path, but tolerant of symlinked locations (/tmp vs /private/tmp)."""
    found = _by_path(conn, path)
    if not found:
        real = os.path.realpath(path)
        if real != path:
            found = _by_path(conn, real)
    return found


def files_at(conn: sqlite3.Connection, path: str) -> int:
    """How many indexed files live at or below a path (with or without resources)."""
    total = 0
    for p in {path, os.path.realpath(path)}:
        base = p.rstrip("/\\")
        total = max(total, conn.execute(
            "SELECT count(*) FROM file WHERE path = ? OR substr(path, 1, ?) IN (?, ?)",
            (base or p, len(base) + 1, base + "/", base + "\\")).fetchone()[0])
    return total


def resolve(conn: sqlite3.Connection, target: str, *,
            cwd: str = "") -> tuple[list[dict[str, Any]], str]:
    """Return (resources, how they were matched). ([], "") when nothing matches."""
    target = (target or "").strip()
    if not target:
        return [], ""

    found = _rows(conn, "uid = ?", (target,))
    if found:
        return found, "uid"

    named = _rows(conn, "name = ?", (target,))
    by_cloud = _rows(conn, "json_valid(properties) AND "
                           "json_extract(properties, '$.cloud_name') = ?", (target,))
    if named or by_cloud:
        seen = {r["uid"] for r in named}
        return named + [r for r in by_cloud if r["uid"] not in seen], "name"

    # i-0abc, sg-1, an ARN, an endpoint: what the cloud import recorded about the resource.
    if len(target) > 3:
        found = _rows(conn, "json_valid(properties) AND ? IN ("
                            + ", ".join(f"json_extract(properties, '$.{k}')" for k in _CLOUD_IDS)
                            + ")", (target,))
        if found:
            return found, "cloud identifier"

    m = _TF_ADDRESS.match(target)
    if m:
        found = _rows(conn, "kind LIKE ? ESCAPE '\\' AND name = ?",
                      ("tf:%" + like_escape(m["type"]), m["name"]))
        if found:
            return found, "terraform address"
    m = _TF_MODULE.match(target)
    if m:
        found = _rows(conn, "kind LIKE 'tf:%module%' AND name = ?", (m["name"],))
        if found:
            return found, "terraform module"

    if re.fullmatch(r"[A-Za-z][\w.]*/[^/\s]+", target):
        from engram.hook.classifier import _kube_kind
        kind, _, name = target.partition("/")
        found = _rows(conn, "lower(kind) = ? AND name = ?", (f"k8s:{_kube_kind(kind)}", name))
        if found:
            return found, "kind/name"

    if target.startswith(("arn:", "s3://", "gs://", "https://sqs.", "projects/", "/subscriptions/")):
        tail = re.split(r"[/:]", re.sub(r"^(?:s3|gs)://([^/]+).*", r"\1", target).rstrip("/"))[-1]
        found = _rows(conn, "name = ? OR (json_valid(properties) AND "
                            "json_extract(properties, '$.cloud_name') = ?)", (tail, tail))
        if found:
            return found, "cloud identifier"

    if "/" in target or "\\" in target or re.search(r"\.(tf|ya?ml|json|tfvars)$", target):
        path = local_path(target)
        candidates = [path] if os.path.isabs(path) else [os.path.join(cwd, path)] if cwd else []
        for candidate in candidates:
            found = resources_at(conn, os.path.normpath(candidate))
            if found:
                return found, "path"
        tail = "/" + re.sub(r"^\./", "", target.replace("\\", "/")).strip("/")
        found = _rows(conn, "replace(file_path, '\\', '/') LIKE ? ESCAPE '\\'",
                      ("%" + like_escape(tail),))
        found = found or _rows(conn, "replace(file_path, '\\', '/') LIKE ? ESCAPE '\\'",
                               ("%" + like_escape(tail) + "/%",))
        if found:
            return found, "partial path"

    found = _rows(conn, "lower(name) = lower(?)", (target,))
    if found:
        return found, "name"
    found = find_resources_for_service(conn, target)
    return (found, "service") if found else ([], "")
