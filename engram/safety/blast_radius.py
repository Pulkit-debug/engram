"""Blast-radius: the primitive that DataTalks.Club would have called first.

Given a (operation, target) pair, return:
  * risk_tier      — green | orange | red
  * action         — proceed | confirm | block
  * dependents     — list of resources/services the target affects
  * environment    — inferred environment of the target
  * reasons        — human-readable bullet list of why the recommendation
  * incident_refs  — recent memory entries mentioning this target

Design:
  * The recommendation NEVER auto-executes. We surface; the agent / human
    decides. (HITL gate per OWASP 2026 guidance.)
  * Tiers are computed from explicit signals only. No model in the loop.
  * Cheap: a few indexed queries per call. Designed to be invoked on every
    Bash tool call as a PreToolUse hook.

Two entry points: assess() takes an (operation, target) pair, assess_command()
takes a whole shell command and returns the worst thing in it.
"""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from engram.graph import (
    RISK_GREEN, RISK_ORANGE, RISK_RED,
    describe_node, get_edges_to, get_user_annotations, like_escape,
)
from engram.host import local_path

if TYPE_CHECKING:
    from engram.hook.classifier import CommandIntent


# ---------------------------------------------------------------------------
# Operation classification.
# ---------------------------------------------------------------------------

# Verbs that DEFINITIONALLY destroy state.
_DESTRUCTIVE_VERBS = frozenset({
    "destroy", "delete", "remove", "rm", "drop", "purge", "wipe",
    "terminate", "uninstall", "scrap",
})

# Verbs that change state but are recoverable / non-deleting.
_MUTATING_VERBS = frozenset({
    "apply", "deploy", "create", "update", "modify", "patch", "scale",
    "rollout", "restart", "set", "configure",
})

# Verbs that are safe.
_READ_VERBS = frozenset({
    "get", "list", "describe", "show", "plan", "diff", "logs", "status",
    "ps", "inspect", "history", "events", "top", "config", "explain",
    "version", "info", "validate", "lint", "fmt", "view", "read",
    "template", "render", "search", "help", "completion",
})


def classify_operation(operation: str) -> str:
    """Bucket an operation string into 'destructive' | 'mutating' | 'read' | 'unknown'.

    Accepts things like 'terraform destroy', 'kubectl delete', 'helm uninstall',
    'rm -rf /etc', or just 'destroy'.
    """
    from engram.hook.classifier import classify

    intent = classify(operation)
    if intent.is_infra_command and intent.op_class:
        return intent.op_class

    # Not a command line we know: look for a verb, including inside
    # compound words such as "delete-db-instance".
    words = [w for w in re.findall(r"[a-z]+", operation.lower())]
    for verbs, name in ((_DESTRUCTIVE_VERBS, "destructive"), (_MUTATING_VERBS, "mutating"),
                        (_READ_VERBS, "read")):
        if any(w in verbs for w in words):
            return name
    return "unknown"


# ---------------------------------------------------------------------------
# Environment inference.
# ---------------------------------------------------------------------------

_PROD_HINTS = frozenset({"prod", "production", "prd", "live"})
_STAGING_HINTS = frozenset({"stag", "staging", "stg", "stage", "preprod", "uat", "qa"})
_DEV_HINTS = frozenset({"dev", "develop", "development", "local", "test", "testing", "sandbox"})
# "non-prod" and "pre-prod" split into two segments; the first one flips the meaning.
_NEGATIONS = frozenset({"non", "not", "no"})


def infer_environment_from_path(path: str, root: str = "") -> str:
    """Best-effort environment inference from a file path or resource name.

    Pass the directory that was indexed as `root` so that only the part of the
    path inside it counts. Otherwise a checkout under ~/dev/ marks everything
    "dev", and a user called "live" marks everything production.
    """
    if not path:
        return ""
    p = path.replace("\\", "/")
    base = root.replace("\\", "/").rstrip("/")
    if base and (p == base or p.startswith(base + "/")):
        p = p[len(base):]
    p = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", p).lower()
    segments = [s for s in re.split(r"[^a-z0-9]+", p) if s]
    found = set()
    for i, seg in enumerate(segments):
        # prod1, prod2 and prod-eu are all production.
        word = seg.rstrip("0123456789") or seg
        prev = segments[i - 1] if i else ""
        if word in ("nonprod", "nonproduction") or (word in _PROD_HINTS and prev in _NEGATIONS):
            found.add("dev")
        elif word in _PROD_HINTS and prev == "pre":
            found.add("staging")
        elif word in _PROD_HINTS:
            found.add("production")
        elif word in _STAGING_HINTS:
            found.add("staging")
        elif word in _DEV_HINTS:
            found.add("dev")
    # The most dangerous reading wins.
    for env in ("production", "staging", "dev"):
        if env in found:
            return env
    return ""


def tier_for_environment(env: str) -> str:
    if env == "production":
        return RISK_RED
    if env == "staging":
        return RISK_ORANGE
    return RISK_GREEN


# ---------------------------------------------------------------------------
# Dependents — who relies on this target?
# ---------------------------------------------------------------------------

def collect_dependents(
    conn: sqlite3.Connection,
    target_kind: str,
    target_id: str,
    *,
    hops: int = 1,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Find resources/files/services that depend on the target.

    A "dependent" is anything with an edge of relation type DEPENDS_ON, USES,
    USES_ENV, MOUNTS, EXPOSES, or CONFIGURES *pointing TO* the target.
    """
    seen: set[tuple[str, str]] = set()
    frontier: list[tuple[str, str]] = [(target_kind, target_id)]
    out: list[dict[str, Any]] = []

    inbound_rel_types = {
        "DEPENDS_ON", "USES", "USES_ENV", "MOUNTS",
        "EXPOSES", "CONFIGURES", "BELONGS_TO",
    }

    for _ in range(hops):
        next_frontier: list[tuple[str, str]] = []
        for kind, ident in frontier:
            for edge in get_edges_to(conn, kind, ident):
                if edge["rel_type"] not in inbound_rel_types:
                    continue
                src_key = (edge["src_kind"], edge["src_id"])
                if src_key in seen:
                    continue
                seen.add(src_key)
                out.append({
                    "kind": edge["src_kind"],
                    "id": edge["src_id"],
                    "rel_type": edge["rel_type"],
                })
                next_frontier.append(src_key)
                if len(out) >= limit:
                    return out
        frontier = next_frontier
        if not frontier:
            break
    return out


# ---------------------------------------------------------------------------
# Recent incidents — memory entries mentioning the target.
# ---------------------------------------------------------------------------

def recent_incidents(
    conn: sqlite3.Connection, target_name: str, *, limit: int = 5,
) -> list[dict[str, Any]]:
    """Memory entries of type 'error' or 'runbook' that name the target as a word."""
    name = target_name.strip()
    if len(name) < 3:
        return []
    rows = conn.execute(
        """
        SELECT id, content, memory_type, created_at, service_name
        FROM memory
        WHERE memory_type IN ('error', 'runbook') AND source <> 'hook-override'
          AND (service_name = ? OR content LIKE ? ESCAPE '\\')
        ORDER BY created_at DESC
        """,
        (name, f"%{like_escape(name)}%"),
    ).fetchall()
    word = re.compile(rf"(?<![\w-]){re.escape(name)}(?![\w-])", re.I)
    hits = [dict(r) for r in rows if r["service_name"] == name or word.search(r["content"])]
    return hits[:limit]


# ---------------------------------------------------------------------------
# The main entrypoint.
# ---------------------------------------------------------------------------

@dataclass
class BlastRadiusResult:
    operation: str
    operation_class: str        # destructive | mutating | read | unknown
    target: str
    resolved_resources: list[dict[str, Any]] = field(default_factory=list)
    environment: str = ""
    risk_tier: str = RISK_GREEN
    action: str = "proceed"     # proceed | confirm | block
    dependents: list[dict[str, Any]] = field(default_factory=list)
    incident_refs: list[dict[str, Any]] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    also_removed: list[dict[str, Any]] = field(default_factory=list)  # parts of the target
    matched_by: str = ""        # how the target was resolved; "" if it was not
    namespace: str = ""


_ACTION_RANK = {"proceed": 0, "confirm": 1, "block": 2}

# Longest list in a JSON answer; the counts are always complete.
_MAX_LISTED = 50

# These describe how a resource is packaged. They don't stop working without it.
_PACKAGING_KINDS = ("helm:values", "kustomize:")

# A kube context with one of these names is a cluster on this machine.
_LOCAL_CONTEXT = re.compile(
    r"^(minikube|docker-desktop|docker-for-desktop|rancher-desktop|orbstack|microk8s|"
    r"colima.*|kind-.*|k3d-.*|k3s-default)$", re.I)

# Deleting these never destroys infrastructure, even though they may contain .tf files.
_DISPOSABLE_DIRS = frozenset({
    ".terraform", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", "target",
    "vendor", ".cache", ".next", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", "coverage",
    ".gradle", ".terragrunt-cache", "cdk.out", "out",
})
_INFRA_FILE = re.compile(
    r"(\.tf|\.tfvars|\.tfstate(\..*)?|^terragrunt\.hcl|^Chart\.yaml|^kustomization\.ya?ml|"
    r"^Pulumi.*\.yaml|^(docker-)?compose.*\.ya?ml)$")


def assess(
    conn: sqlite3.Connection,
    operation: str,
    target: str = "",
    *,
    namespace: str = "",
    cwd: str = "",
) -> BlastRadiusResult:
    """The single function an agent calls before any destructive action.

    `operation` may be a bare phrase ("terraform destroy") or a full command;
    a namespace, profile or target written in the command is taken into account.
    Pass `cwd` when the command acts on its directory, as terraform does.

    Returns a fully-populated BlastRadiusResult. Never raises on missing data;
    an unknown target of a destructive operation is RISK_ORANGE with
    action='confirm' (better to ask than to silently miss), unless the same files bring it
    back, as after a local `docker compose down`.
    """
    from engram.hook.classifier import CommandIntent, classify

    intent = classify(operation, cwd)
    if not intent.is_infra_command:
        intent = CommandIntent(operation, "", True, op_class=classify_operation(operation),
                               cwd=local_path(cwd))
    intent.operation = operation
    target = (target or "").strip()
    if target and target not in intent.targets:
        intent.targets = [target, *intent.targets]
        intent.directory_scoped = False
        if intent.paths and "/" not in target:
            intent.paths = []
    if namespace:
        intent.namespace = namespace
    result = assess_intent(conn, intent)
    result.target = target or result.target
    return result


def assess_command(
    conn: sqlite3.Connection | None, command: str, *, cwd: str = "", ambient: bool = True,
) -> BlastRadiusResult | None:
    """Assess every infrastructure command in a shell string; return the worst result.

    None means the string runs nothing that touches infrastructure. With
    `ambient`, the current kube context, AWS profile and similar are read too.
    Works without a graph (conn=None), from names and paths alone.
    """
    from engram.hook.ambient import add_ambient_hints
    from engram.hook.classifier import classify_all

    worst: BlastRadiusResult | None = None
    for intent in classify_all(command, cwd):
        if ambient and intent.op_class != "read":
            add_ambient_hints(intent)
        result = assess_intent(conn, intent)
        if worst is None or (_ACTION_RANK[result.action], _tier_rank(result.risk_tier)) > \
                (_ACTION_RANK[worst.action], _tier_rank(worst.risk_tier)):
            worst = result
    return worst


def assess_intent(
    conn: sqlite3.Connection | None, intent: "CommandIntent",
) -> BlastRadiusResult:
    """Assess one parsed command against the graph."""
    op_class = intent.op_class or "unknown"
    tool = intent.operation.split(" ", 1)[0]
    result = BlastRadiusResult(
        operation=intent.operation, operation_class=op_class,
        target=" ".join(intent.targets) or intent.target, namespace=intent.namespace,
    )

    # Step 1: what does it touch?
    resources, result.matched_by = _resolve_intent(conn, intent, tool) if conn else ([], "")
    result.resolved_resources = resources

    if tool in ("rm", "find") and intent.paths and not resources \
            and not any(_holds_infra(conn, p) for p in intent.paths):
        result.reasons.append("No infrastructure files under that path.")
        return result

    # Step 2: which environment is that?
    acting = _acting(resources, intent, tool)
    annotations = {r["uid"]: a for r in acting
                   if conn and (a := get_user_annotations(conn, r["uid"]))}
    local = bool(intent.kube_context and _LOCAL_CONTEXT.match(intent.kube_context))
    result.environment, why = _environment(conn, intent, acting, annotations)
    if local:
        result.environment = "dev"
        why = f"the kube context '{intent.kube_context}' is a cluster on this machine"

    # Step 3: who relies on it, and what goes down with it?
    if conn and op_class != "read":
        _relations(conn, intent, result, acting)

    # Step 4: has this target hurt before?
    if conn:
        found: dict[str, dict[str, Any]] = {}
        for name in intent.targets[:10]:
            for ref in recent_incidents(conn, name):
                found.setdefault(ref["id"], ref)
        result.incident_refs = list(found.values())[:5]

    # Step 5: tier and action.
    tier = tier_for_environment(result.environment)
    if op_class == "destructive" and intent.restorable and tier == RISK_GREEN:
        result.risk_tier, result.action = RISK_GREEN, "proceed"
    elif op_class == "destructive":
        # Only production is ever blocked. A count of dependents is reported, not judged:
        # it says how much is connected, not how much it would hurt.
        result.risk_tier = RISK_RED if tier == RISK_RED else RISK_ORANGE
        result.action = "block" if result.risk_tier == RISK_RED and intent.precise else "confirm"
    elif op_class == "read":
        result.risk_tier, result.action = RISK_GREEN, "proceed"
    else:
        if op_class == "unknown":
            tier = max(RISK_ORANGE, tier, key=_tier_rank)
        # Changing production is normal work, but a person should say yes.
        result.risk_tier = tier
        result.action = "proceed" if tier == RISK_GREEN else "confirm"

    _explain(result, intent, why, annotations)
    return result


def _resolve_intent(
    conn: sqlite3.Connection, intent: "CommandIntent", tool: str,
) -> tuple[list[dict[str, Any]], str]:
    from engram.safety.resolve import _LOCAL_TOOLS, in_family, resolve, resources_at

    found: dict[str, dict[str, Any]] = {}
    how = ""
    for path in intent.paths:
        for r in resources_at(conn, path):
            found[r["uid"]] = r
            how = "path"
    if not intent.paths:
        for target in intent.targets:
            rows, matched = resolve(conn, target, cwd=intent.cwd)
            if tool in _LOCAL_TOOLS:
                rows = [r for r in rows if in_family(r["kind"], tool)]
            if rows:
                how = how or matched
            found.update((r["uid"], r) for r in rows)

    if intent.directory_scoped and intent.cwd:
        here = resources_at(conn, intent.cwd)
        if tool in ("terraform", "tofu") or (tool == "terragrunt" and here):
            # Terraform loads one directory, not the tree below it.
            real = {intent.cwd, os.path.realpath(intent.cwd)}
            here = [r for r in here if r["kind"].startswith("tf:")
                    and os.path.dirname(r["file_path"]) in real] or \
                   ([] if tool != "terragrunt" else here)
        elif tool in _LOCAL_TOOLS:
            here = [r for r in here if r["kind"].startswith("compose:")
                    and os.path.dirname(r["file_path"]) in
                    {intent.cwd, os.path.realpath(intent.cwd)}]
        for r in here:
            found[r["uid"]] = r
            how = "directory"

    rows = list(found.values())
    if intent.namespace and intent.uses_kube:
        # `-n staging` rules out the resource of the same name in prod.
        rows = [r for r in rows if not r["kind"].startswith("k8s:")
                or r["namespace"] in ("", intent.namespace)]
    return rows, how if rows else ""


def _relations(
    conn: sqlite3.Connection, intent: "CommandIntent", result: BlastRadiusResult,
    acting: list[dict[str, Any]],
) -> None:
    """Fill in `dependents` and `also_removed`.

    One thing defined in several files (a base, an overlay, a rendered copy) counts once.
    """
    def identity(node: dict[str, Any]) -> tuple[str, ...]:
        if node["kind"] == "resource":
            return (node["resource_kind"], node["name"], node["namespace"])
        return (node["kind"], node["id"])

    own_ids = {r["uid"] for r in result.resolved_resources}
    own_files = {r["file_path"] for r in result.resolved_resources} if intent.paths or \
        intent.directory_scoped else set()
    seen = {(r["kind"], r["name"], r["namespace"]) for r in result.resolved_resources}
    parts: dict[tuple[str, ...], dict[str, Any]] = {}
    others: dict[tuple[str, ...], dict[str, Any]] = {}

    for r in acting[:50]:
        if r["kind"] == "k8s:Namespace":
            for row in conn.execute(
                    "SELECT uid FROM resource WHERE namespace = ? AND kind LIKE 'k8s:%' "
                    "AND uid <> ? LIMIT 200", (r["name"], r["uid"])):
                node = describe_node(conn, "resource", row["uid"])
                parts.setdefault(identity(node), node)
        for dep in collect_dependents(conn, "resource", r["uid"], hops=1, limit=200):
            if dep["id"] in own_ids or dep["id"] in own_files:
                continue
            node = {**describe_node(conn, dep["kind"], dep["id"]), "rel_type": dep["rel_type"]}
            if node.get("resource_kind", "").startswith(_PACKAGING_KINDS):
                continue
            key = identity(node)
            if key not in seen:
                (parts if dep["rel_type"] == "BELONGS_TO" else others).setdefault(key, node)

    result.also_removed = list(parts.values())
    result.dependents = [n for key, n in others.items() if key not in parts]


def _acting(
    resources: list[dict[str, Any]], intent: "CommandIntent", tool: str,
) -> list[dict[str, Any]]:
    """The matches this tool can act on. Others that share the name are only context."""
    from engram.safety.resolve import in_family

    acting = [r for r in resources if in_family(r["kind"], tool)]
    if not acting and not (intent.uses_kube and intent.namespace):
        return resources
    return acting


def _environment(
    conn: sqlite3.Connection | None, intent: "CommandIntent", acting: list[dict[str, Any]],
    annotations: dict[str, dict[str, str]],
) -> tuple[str, str]:
    """The most dangerous environment any signal points at, and which signal it was."""
    signals: list[tuple[str, str]] = []
    for r in acting:
        said = annotations.get(r["uid"], {}).get("environment", "")
        env = said or r.get("environment", "")
        if env:
            env = infer_environment_from_path(env) or env
            source = "you annotated it" if said else f"{r['kind']} {r['name']} in {r['file_path']}"
            signals.append((env, source))
    if annotations and signals and any(a.get("environment") for a in annotations.values()):
        return _worst(signals)             # the user said so: names no longer get a vote

    for name in intent.targets:
        signals.append((infer_environment_from_path(os.path.basename(name.rstrip("/")) or name),
                        f"the name '{name}'"))
    if intent.namespace:
        signals.append((infer_environment_from_path(intent.namespace),
                        f"namespace '{intent.namespace}'"))
        if conn and intent.uses_kube:
            row = conn.execute(
                "SELECT environment FROM resource WHERE namespace = ? AND kind LIKE 'k8s:%' "
                "AND environment = 'production' LIMIT 1", (intent.namespace,)).fetchone()
            if row:
                signals.append(("production", f"other resources in namespace '{intent.namespace}'"))
    if intent.kube_context:
        signals.append((infer_environment_from_path(intent.kube_context),
                        f"kube context '{intent.kube_context}'"))
    for hint in intent.hints:
        # .../resourceGroups/shop-prod/providers/...: any part of a URL's path can say it.
        url = re.match(r"https?://[^/]+/(.*)", hint)
        signals.append((infer_environment_from_path(url[1] if url else os.path.basename(hint)),
                        f"'{hint}'"))
    if not acting:
        for path in intent.paths or ([intent.cwd] if intent.directory_scoped and intent.cwd
                                     else []):
            signals.append((infer_environment_from_path(_repo_relative(path)), f"path {path}"))
    return _worst(signals)


def _worst(signals: list[tuple[str, str]]) -> tuple[str, str]:
    for env in ("production", "staging"):
        for found, source in signals:
            if found == env:
                return env, source
    return next(((e, s) for e, s in signals if e), ("", ""))


def _repo_relative(path: str) -> str:
    """The part of a path that describes the project: from its git root down."""
    probe = path
    while True:
        if os.path.exists(os.path.join(probe, ".git")):
            return os.path.relpath(path, os.path.dirname(probe))
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    return "/".join(path.replace("\\", "/").rstrip("/").split("/")[-2:])


def _holds_infra(conn: sqlite3.Connection | None, path: str) -> bool:
    """Would deleting this path delete infrastructure code or state?"""
    from engram.safety.resolve import files_at

    name = os.path.basename(path.rstrip("/\\"))
    if name in _DISPOSABLE_DIRS:
        return False
    if _INFRA_FILE.search(name):
        return True
    if conn and files_at(conn, path):
        return True
    if any(ch in name for ch in "*?["):
        path = os.path.dirname(path)
    looked = 0
    for _root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d not in _DISPOSABLE_DIRS and d != ".git"]
        if any(_INFRA_FILE.search(f) for f in files):
            return True
        looked += 1 + len(files)
        if looked > 3000:                  # this runs before every rm; stay quick
            break
    return False


def _explain(
    result: BlastRadiusResult, intent: "CommandIntent", why: str,
    annotations: dict[str, dict[str, str]],
) -> None:
    say = result.reasons.append
    operation = intent.operation
    if result.operation_class == "destructive":
        say(f"Operation '{operation}' is destructive (deletes/destroys state).")
    elif result.operation_class == "mutating":
        say(f"Operation '{operation}' mutates state.")
    elif result.operation_class == "read":
        say(f"Operation '{operation}' is read-only.")
    else:
        say(f"Operation '{operation}' could not be classified — treating cautiously.")

    because = f" ({why})" if why else ""
    if result.environment == "production":
        say(f"Target is in PRODUCTION{because}.")
    elif result.environment == "staging":
        say(f"Target is in staging{because}.")
    elif result.environment:
        say(f"Target environment: {result.environment}{because}.")
    else:
        say("Target environment could not be inferred.")

    if not intent.precise:
        say("What exactly this deletes is not visible from the command.")
    if not result.resolved_resources and result.operation_class != "read":
        if intent.targets:
            say(f"No Resource matched '{result.target}' in the graph — confirm the target name, "
                "and re-run `engram index` if it changed recently.")
        elif intent.directory_scoped and intent.cwd:
            say(f"Nothing indexed for {intent.cwd} — run `engram index --path` on this repo.")
        else:
            say("No target was given, so its dependents are unknown.")
    if result.also_removed and result.operation_class == "destructive":
        say(f"{len(result.also_removed)} more thing(s) go with it: "
            f"{_names(result.also_removed)}.")
    if result.dependents:
        say(f"{len(result.dependents)} dependent resource(s) found: {_names(result.dependents)}.")
    if result.incident_refs:
        say(f"{len(result.incident_refs)} prior incident/runbook memory(s) mention this target.")

    # Surface user annotations: they're the "I told Engram so" reasons.
    said: set[str] = set()
    for anns in annotations.values():
        for key, text in (("owner", "User-set owner: {}."), ("runbook", "User-attached runbook: {}"),
                          ("note", "User note: {}")):
            if key in anns:
                said.add(text.format(anns[key]))
    result.reasons.extend(sorted(said))


def _names(nodes: list[dict[str, Any]], limit: int = 5) -> str:
    more = len(nodes) - limit
    return ", ".join(n["label"] for n in nodes[:limit]) + (f" and {more} more" if more > 0 else "")


def to_payload(result: BlastRadiusResult) -> dict[str, Any]:
    """The JSON shape shared by the MCP tool and `engram assess --json`."""
    return {
        "action": result.action,
        "risk_tier": result.risk_tier,
        "environment": result.environment,
        "operation": result.operation,
        "operation_class": result.operation_class,
        "target": result.target,
        "namespace": result.namespace,
        "matched_by": result.matched_by,
        "reasons": result.reasons,
        "dependent_count": len(result.dependents),
        "dependents": result.dependents[:_MAX_LISTED],
        "also_removed_count": len(result.also_removed),
        "also_removed": [n["label"] for n in result.also_removed[:_MAX_LISTED]],
        "resolved_resources": [
            {k: r.get(k, "") for k in
             ("uid", "kind", "name", "namespace", "environment", "file_path")}
            for r in result.resolved_resources[:_MAX_LISTED]
        ],
        "incident_refs": result.incident_refs,
    }


def _tier_rank(tier: str) -> int:
    return {RISK_GREEN: 0, RISK_ORANGE: 1, RISK_RED: 2}.get(tier, 1)
