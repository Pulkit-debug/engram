"""The pass that turns per-file facts into one graph.

A file cannot say on its own who depends on it, or whether it runs in production:
the ConfigMap is in the next file, the namespace is in an overlay, the tag is in
locals.tf. So extractors record what each file refers to, the crawler stores that
in `file_facts`, and this module works out everything that crosses files:

  * edges between resources, plus USES_ENV and value-match edges
  * each resource's final environment, risk tier, namespace and cloud_name

The result is a pure function of the stored facts. Every run computes it for all
indexed files and writes only the difference, which is why edges are right after
any sequence of edits, and why an interrupted run heals itself.

Names are matched by kind and only within a scope: one Terraform directory, one
compose project, one chart, or one repository and namespace for Kubernetes. Two
repositories are never joined because they both have a ConfigMap called "config".
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable

from engram.db import transaction
from engram.extractors.base import (
    best_environment,
    environment_from_name,
    environment_of,
    is_env_key,
)
from engram.extractors.yaml_ext import _CLUSTER_SCOPED
from engram.graph import upsert_technology
from engram.safety.blast_radius import infer_environment_from_path, tier_for_environment

logger = logging.getLogger(__name__)

FACTS_TABLE = """
CREATE TABLE IF NOT EXISTS file_facts (
    path   TEXT PRIMARY KEY REFERENCES file(path) ON DELETE CASCADE,
    root   TEXT NOT NULL,   -- outermost directory this file was indexed under
    repo   TEXT NOT NULL,   -- enclosing git repository, or ''
    facts  TEXT NOT NULL    -- JSON written by the crawler, read only by linker.py
)"""

# Set by everyone, so a match on one of these across repositories means nothing.
_GENERIC_ENV_NAMES = frozenset({
    "PORT", "HOST", "DEBUG", "ENV", "ENVIRONMENT", "NODE_ENV", "LOG_LEVEL", "LOGLEVEL", "TZ",
    "LANG", "LC_ALL", "VERSION", "TAG", "NAME", "CI", "TERM", "HOSTNAME", "NAMESPACE", "REGION",
    "AWS_REGION", "AWS_PROFILE", "AWS_DEFAULT_REGION", "PYTHONPATH", "PYTHONUNBUFFERED", "GOPATH",
    "GOOS", "GOARCH", "CGO_ENABLED", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "KUBECONFIG",
    "DATABASE_URL", "REDIS_URL", "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB",
    "MYSQL_ROOT_PASSWORD", "MYSQL_DATABASE", "MYSQL_USER", "MYSQL_PASSWORD",
})
_DANGER = {"production": 2, "staging": 1}
_TIER_RANK = {"green": 0, "orange": 1, "red": 2}
_TEMPLATE_RE = re.compile(r"\$\{(var|local)\.([\w-]+)\}")

EdgeKey = tuple[str, str, str, str, str]


@dataclass
class LinkStats:
    edges_added: int = 0
    edges_removed: int = 0


@dataclass
class _Resource:
    uid: str
    path: str
    kind: str
    name: str
    raw_namespace: str
    link: dict[str, Any]
    signals: list[tuple[str, str]]
    stored: tuple[str, str, str, str]        # namespace, environment, risk_tier, properties
    namespaces: frozenset[str] = frozenset()
    environment: str = ""
    cloud_name: str = ""


@dataclass
class _File:
    path: str
    root: str
    repo: str
    facts: dict[str, Any]
    stored_tier: str
    directory: str = ""
    environment: str = ""                    # from the path alone
    resources: list[_Resource] = field(default_factory=list)


@dataclass
class _Plan:
    """What has to change in the database."""
    add: list[tuple[EdgeKey, str]] = field(default_factory=list)
    remove: list[int] = field(default_factory=list)
    resources: list[tuple[str, str, str, str, str]] = field(default_factory=list)
    tiers: list[tuple[str, str]] = field(default_factory=list)
    technologies: list[str] = field(default_factory=list)            # to delete
    new_technologies: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return any(vars(self).values())


def link(conn: sqlite3.Connection) -> LinkStats:
    """Bring edges and derived columns up to date with the stored facts."""
    for _attempt in range(4):
        # The plan is worked out without holding the write lock. If another process
        # wrote meanwhile it may be stale, so check before applying it.
        version = _data_version(conn)
        plan = _Linker(conn).plan()
        if not plan:
            return LinkStats()
        with transaction(conn):
            if _data_version(conn) == version:
                return _apply(conn, plan)
    with transaction(conn):
        return _apply(conn, _Linker(conn).plan())


def _data_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA main.data_version").fetchone()[0]


def _apply(conn: sqlite3.Connection, plan: _Plan) -> LinkStats:
    conn.executemany("DELETE FROM edge WHERE id = ?", [(i,) for i in plan.remove])
    conn.executemany(
        "INSERT INTO edge(src_kind, src_id, dst_kind, dst_id, rel_type, properties) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(src_kind, src_id, dst_kind, dst_id, rel_type) "
        "DO UPDATE SET properties = excluded.properties",
        [(*key, props) for key, props in plan.add])
    conn.executemany(
        "UPDATE resource SET namespace = ?, environment = ?, risk_tier = ?, properties = ? "
        "WHERE uid = ?", plan.resources)
    conn.executemany("UPDATE file SET risk_tier = ? WHERE path = ?", plan.tiers)
    conn.executemany("DELETE FROM technology WHERE name = ?", [(t,) for t in plan.technologies])
    for name in plan.new_technologies:
        upsert_technology(conn, name)
    return LinkStats(edges_added=len(plan.add), edges_removed=len(plan.remove))


# ---------------------------------------------------------------------------
# Paths.
# ---------------------------------------------------------------------------

def is_inside(path: str, directory: str) -> bool:
    return path == directory or path.startswith(directory.rstrip(os.sep) + os.sep)


def environment_base(root: str, repo: str) -> str:
    """The directory whose sub-path may speak for a file's environment.

    The name of the indexed directory (or its repository) counts, so indexing
    infra/prod keeps "prod". The name of a folder that merely holds several
    repositories does not, unless it says production: ~/dev is not an environment.
    """
    if repo and is_inside(root, repo):
        return os.path.dirname(repo)
    if repo and environment_of(os.path.basename(root)) not in _DANGER:
        return root
    return os.path.dirname(root)


def _distance(a: str, b: str) -> int:
    """How far apart two files are: levels from a's directory up to a shared one."""
    parts_a, parts_b = a.split(os.sep)[:-1], b.split(os.sep)[:-1]
    common = 0
    for x, y in zip(parts_a, parts_b):
        if x != y:
            break
        common += 1
    return len(parts_a) - common


def _closest(candidates: Iterable[_Resource], path: str) -> list[_Resource]:
    """The nearest candidates to a file. Equally near ones all count: a base refers
    to the ConfigMap of every overlay."""
    ranked = [(c.path != path, _distance(path, c.path), c) for c in candidates]
    if not ranked:
        return []
    best = min(r[:2] for r in ranked)
    return [r[2] for r in ranked if r[:2] == best]


def _worst(environments: Iterable[str]) -> str:
    """The most dangerous environment, ignoring everything below staging."""
    return max((e for e in environments if e in _DANGER), key=_DANGER.__getitem__, default="")


# ---------------------------------------------------------------------------
# The linker.
# ---------------------------------------------------------------------------

class _Linker:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.files: dict[str, _File] = {}
        self.by_uid: dict[str, _Resource] = {}
        self.by_file: dict[tuple[str, str, str], list[_Resource]] = defaultdict(list)
        self.by_dir: dict[tuple[str, str, str], list[_Resource]] = defaultdict(list)
        self.k8s: dict[tuple[str, str], list[_Resource]] = defaultdict(list)
        self.workloads: list[_Resource] = []
        self.dir_files: dict[str, list[_File]] = defaultdict(list)
        self.edges: dict[EdgeKey, str] = {}
        self.used_by: dict[str, set[str]] = defaultdict(set)    # file -> environments
        self._load()

    def _load(self) -> None:
        for row in self.conn.execute(
                "SELECT f.path, f.risk_tier, x.root, x.repo, x.facts FROM file f "
                "JOIN file_facts x ON x.path = f.path ORDER BY f.path"):
            file = _File(row["path"], row["root"], row["repo"], json.loads(row["facts"]),
                         row["risk_tier"], os.path.dirname(row["path"]))
            file.environment = infer_environment_from_path(
                file.path, environment_base(file.root, file.repo))
            self.files[file.path] = file
            self.dir_files[file.directory].append(file)
        for row in self.conn.execute(
                "SELECT uid, file_path, kind, name, namespace, environment, risk_tier, properties "
                "FROM resource ORDER BY file_path, kind, name, namespace, uid"):
            file = self.files.get(row["file_path"])
            if file is None:
                continue  # imported from a cloud or cluster: not ours to touch
            facts = file.facts["resources"].get(row["uid"], {})
            res = _Resource(
                uid=row["uid"], path=file.path, kind=row["kind"], name=row["name"],
                raw_namespace=facts.get("namespace", ""), link=facts,
                signals=[tuple(s) for s in facts.get("signals", [])],
                stored=(row["namespace"], row["environment"], row["risk_tier"], row["properties"]))
            res.namespaces = frozenset({res.raw_namespace})
            file.resources.append(res)
            self.by_uid[res.uid] = res
            self.by_file[(file.path, res.kind, res.name)].append(res)
            self.by_dir[(file.directory, res.kind, res.name)].append(res)
            if res.kind.startswith("k8s:"):
                self.k8s[(res.kind, res.name)].append(res)
                if "pod_labels" in facts:
                    self.workloads.append(res)
            if "provides" in facts:
                self.k8s[tuple(facts["provides"])].append(res)

    def plan(self) -> _Plan:
        self._link_kustomize()
        self._link_references()
        self._link_kubernetes()
        self._link_environment_variables()
        self._infer_environments()
        plan = _Plan()
        self._diff_edges(plan)
        self._diff_resources(plan)
        return plan

    def _add(self, src: tuple[str, str], dst: tuple[str, str], rel: str, props: dict) -> None:
        # First one wins, so an explicit depends_on is not overwritten by "implicit".
        self.edges.setdefault((*src, *dst, rel), json.dumps(props))

    def _connect(self, src: _Resource, targets: Iterable[_Resource], rel: str, props: dict) -> bool:
        found = False
        for target in targets:
            if target.uid != src.uid:
                self._add(("resource", src.uid), ("resource", target.uid), rel, props)
                found = True
        return found

    # -- References recorded by extractors ---------------------------------

    def _link_references(self) -> None:
        for file in self.files.values():
            for sk, sid, dk, did, rel, props in file.facts["edges"]:
                self._add((sk, sid), (dk, did), rel, props)
            for sid, target_kind, kind, name, namespace, scope, rel, props, fallback in file.facts["refs"]:
                src = self.by_uid.get(sid)
                if src is None:
                    continue
                if target_kind == "file":
                    target = self._path(file, name)
                    if target in self.files:
                        self._add(("resource", sid), ("file", target), rel, props)
                    continue
                targets = getattr(self, f"_find_{scope}")(file, src, kind, name, namespace)
                if not self._connect(src, targets, rel, props) and fallback:
                    self._add(("resource", sid), ("technology", fallback), rel, props)
            for res in file.resources:
                for kind, name, via in self._through_locals(file.directory, res.link.get("locals", ())):
                    self._connect(res, self.by_dir[(file.directory, kind, name)], "DEPENDS_ON",
                                  {"implicit": True, "via": f"local.{via}"})

    def _path(self, file: _File, relative: str) -> str:
        for call, value in (("path.module", file.directory), ("get_terragrunt_dir()", file.directory),
                            ("get_repo_root()", file.repo or file.root)):
            relative = relative.replace("${" + call + "}", value)
        path = os.path.normpath(os.path.join(file.directory, relative))
        if path not in self.files and path not in self.dir_files:
            path = os.path.realpath(path)
        return path

    # One finder per ExtractedEdge.scope.

    def _find_file(self, file: _File, _src: _Resource, kind: str, name: str, _ns: str) -> list[_Resource]:
        return self.by_file[(file.path, kind, name)]

    def _find_dir(self, file: _File, _src: _Resource, kind: str, name: str, _ns: str) -> list[_Resource]:
        return self.by_dir[(file.directory, kind, name)]

    def _find_path(self, file: _File, _src: _Resource, kind: str, name: str, _ns: str) -> list[_Resource]:
        target = self.files.get(self._path(file, name))
        return [r for r in target.resources if r.kind == kind] if target else []

    def _find_compose(self, file: _File, _src: _Resource, kind: str, name: str,
                      other_file: str) -> list[_Resource]:
        if other_file:
            return self.by_file[(self._path(file, other_file), kind, name)]
        # docker-compose.override.yml may depend on a service of docker-compose.yml.
        return self.by_file[(file.path, kind, name)] or self.by_dir[(file.directory, kind, name)]

    def _find_unit(self, file: _File, _src: _Resource, kind: str, name: str, _ns: str) -> list[_Resource]:
        directory = self._path(file, name)
        return [r for f in self.dir_files.get(directory, ()) for r in f.resources if r.kind == kind]

    def _find_srcdir(self, file: _File, _src: _Resource, _kind: str, name: str,
                     _ns: str) -> list[_Resource]:
        """Everything a local module source declares."""
        return [r for f in self.dir_files.get(self._path(file, name), ()) for r in f.resources
                if r.kind.startswith("tf:") and not r.kind.startswith("tf:data:")]

    def _find_chart(self, file: _File, _src: _Resource, kind: str, name: str,
                    location: str) -> list[_Resource]:
        def chart_in(directory: str) -> list[_Resource]:
            return [r for f in self.dir_files.get(directory, ()) for r in f.resources if r.kind == kind]

        if location:                                    # repository: file://../common
            return chart_in(self._path(file, location))
        if file.path.endswith(("Chart.yaml", "Chart.yml", "Chart.template.yaml")):
            vendored = chart_in(os.path.join(file.directory, "charts", name))
            return vendored or _closest(
                (r for f in self.files.values() if self._boundary(f) == self._boundary(file)
                 and f.path != file.path for r in f.resources if (r.kind, r.name) == (kind, name)),
                file.path)
        # A template or values file belongs to the chart around it.
        directory = file.directory
        while is_inside(directory, file.root) and not (found := chart_in(directory)):
            parent = os.path.dirname(directory)
            if parent == directory:
                break
            directory = parent
        else:
            return found if is_inside(directory, file.root) else []
        return []

    # -- Terraform ---------------------------------------------------------

    def _through_locals(self, directory: str, names: Iterable[str]) -> list[tuple[str, str, str]]:
        """(kind, name, via) of every resource reached by following locals."""
        out: list[tuple[str, str, str]] = []
        for first in names:
            stack, seen = [first], {first}
            while stack:
                for facts in self._terraform(directory).locals.get(stack.pop(), ()):
                    for kind, name in facts.get("refs", ()):
                        if kind != "tf:local":
                            out.append((kind, name, first))
                        elif name not in seen:
                            seen.add(name)
                            stack.append(name)
        return out

    def _terraform(self, directory: str) -> "_TerraformDir":
        if not hasattr(self, "_tf_dirs"):
            self._tf_dirs: dict[str, _TerraformDir] = {}
            for file in self.files.values():
                facts = file.facts["file"].get("tf")
                if facts and "tfvars" not in facts:
                    self._tf_dirs.setdefault(file.directory, _TerraformDir()).add(facts)
            for file in self.files.values():
                facts = file.facts["file"].get("tf")
                if facts and "tfvars" in facts:
                    # envs/prod.tfvars configures the module in the directory above.
                    owner = file.directory
                    while not any(f.path.endswith(".tf") for f in self.dir_files.get(owner, ())) \
                            and owner != file.root and is_inside(owner, file.root):
                        owner = os.path.dirname(owner)
                    self._tf_dirs.setdefault(owner, _TerraformDir()).add_tfvars(
                        file, facts["tfvars"], certain=facts["auto"] and owner == file.directory)
        return self._tf_dirs.setdefault(directory, _TerraformDir())

    # -- Kubernetes --------------------------------------------------------

    def _boundary(self, file: _File) -> str:
        """The directory outside which a bare name means something else."""
        head, sep, _tail = file.path.rpartition(f"{os.sep}templates{os.sep}")
        if sep and is_inside(head, file.root):
            return head  # a chart is released as one unit
        return file.repo or file.root

    def _k8s_visible(self, src: _Resource, candidates: Iterable[_Resource],
                     namespace: str = "") -> list[_Resource]:
        """Candidates in the same boundary and namespace, nearest first."""
        file = self.files[src.path]
        boundary = self._boundary(file)
        wanted = src.namespaces
        if namespace and namespace != src.raw_namespace:
            wanted = frozenset({namespace})
        wanted = frozenset(n or "default" for n in wanted)
        exact, loose = [], []
        for c in candidates:
            if c.uid == src.uid or self._boundary(self.files[c.path]) != boundary:
                continue
            theirs = frozenset(n or "default" for n in c.namespaces)
            src_kind, dst_kind = src.kind.removeprefix("k8s:"), c.kind.removeprefix("k8s:")
            if dst_kind in _CLUSTER_SCOPED or (src_kind in _CLUSTER_SCOPED and not namespace) \
                    or wanted & theirs:
                exact.append(c)
            # `kubectl apply -n payments` on a directory where only some files name it.
            elif os.path.dirname(c.path) == file.directory and ("" in c.namespaces or (
                    "" in src.namespaces and not namespace)):
                loose.append(c)
        return _closest(exact, src.path) or _closest(loose, src.path)

    def _find_k8s(self, _file: _File, src: _Resource, kind: str, name: str,
                  namespace: str) -> list[_Resource]:
        return self._k8s_visible(src, self.k8s.get((kind, name), ()), namespace)

    def _link_kubernetes(self) -> None:
        definitions: dict[str, list[_Resource]] = defaultdict(list)
        for res in self.by_uid.values():
            if "defines" in res.link:
                definitions[res.link["defines"]].append(res)
        by_label: dict[tuple[str, str], list[_Resource]] = defaultdict(list)
        for workload in self.workloads:
            for item in workload.link["pod_labels"].items():
                by_label[item].append(workload)

        for res in self.by_uid.values():
            if selector := res.link.get("selects"):
                first = min(selector.items(), key=lambda item: len(by_label.get(item, ())))
                matching = [w for w in by_label.get(first, ())
                            if selector.items() <= w.link["pod_labels"].items()]
                self._connect(res, self._k8s_visible(res, matching), "DEPENDS_ON", {"via": "selector"})
            if definition := res.link.get("instance_of"):
                repo = self.files[res.path].repo or self.files[res.path].root
                self._connect(res, _closest(
                    (d for d in definitions.get(definition, ())
                     if repo == (self.files[d.path].repo or self.files[d.path].root)),
                    res.path), "DEPENDS_ON", {"via": "crd"})
            # Kustomize moved it into a namespace the manifest does not mention.
            if res.kind.startswith("k8s:") and res.namespaces != {res.raw_namespace}:
                for namespace in sorted(res.namespaces - {res.raw_namespace, ""}):
                    self._connect(res, self._k8s_visible(res, self.k8s.get(
                        ("k8s:Namespace", namespace), ())), "BELONGS_TO", {"via": "namespace"})

    # -- Kustomize ---------------------------------------------------------

    def _link_kustomize(self) -> None:
        overlays = {f.path: f for f in self.files.values() if "kustomize" in f.facts["file"]}
        if not overlays:
            return
        in_dir = {f.directory: f for f in overlays.values()}
        includes: dict[str, tuple[list[_File], list[_File]]] = {}
        nested: set[str] = set()
        for file in overlays.values():
            plain, inner = [], []
            for item in file.facts["file"]["kustomize"]["includes"]:
                path = self._path(file, item)
                if path in in_dir and in_dir[path] is not file:
                    inner.append(in_dir[path])
                    nested.add(in_dir[path].path)
                elif path in self.files and path not in overlays:
                    plain.append(self.files[path])
            includes[file.path] = (plain, inner)

        namespaces: dict[str, set[str]] = defaultdict(set)      # file -> namespaces it lands in
        for file in overlays.values():
            closure: dict[str, _File] = {}
            stack: list[tuple[_File, str, frozenset[str]]] = [(file, "", frozenset())]
            environments = []
            while stack:
                current, namespace, above = stack.pop()
                if current.path in above:
                    continue
                facts = current.facts["file"]["kustomize"]
                # The outermost overlay has the last word on the namespace.
                namespace = namespace or facts["namespace"]
                environments.append(facts["env"] or environment_of(namespace) or current.environment)
                plain, inner = includes[current.path]
                members = [*plain, current] if current is not file else plain
                for member in members:
                    closure[member.path] = member
                    if file.path not in nested:
                        namespaces[member.path].add(namespace)
                if current is file and file.path not in nested:
                    namespaces[file.path].add(namespace)
                stack += [(i, namespace, above | {current.path}) for i in inner]
            own = next((r for r in file.resources if r.kind == "kustomize:kustomization"), None)
            environment = _worst(environments)
            for member in closure.values():
                self.used_by[member.path].add(environment)
                if own:
                    self._connect(own, [r for r in member.resources
                                        if r.kind.startswith(("k8s:", "kustomize:"))], "USES", {})

        for path, found in namespaces.items():
            for res in self.files[path].resources:
                if res.kind.startswith("k8s:") and res.kind.removeprefix("k8s:") not in _CLUSTER_SCOPED:
                    res.namespaces = frozenset(n or res.raw_namespace for n in found)

    # -- Environment variables ---------------------------------------------

    def _link_environment_variables(self) -> None:
        """USES_ENV from each file that reads a variable to where it is defined.

        Definitions in the same repository win. Only when there are none does a
        name reach across repositories. A name everybody uses, such as PORT, only
        counts when it is defined in the same directory or in one above it.
        """
        definitions: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        for uid, name, path in self.conn.execute(
                "SELECT uid, name, file_path FROM entity WHERE entity_type IN ('env_var', 'env_def') "
                "ORDER BY file_path, uid"):
            definitions[name].append((uid, path, self._repo_of(path)))
        for name, path in self.conn.execute(
                "SELECT DISTINCT name, file_path FROM entity "
                "WHERE entity_type IN ('env_ref', 'env_use') ORDER BY file_path, name"):
            if path not in self.files:
                continue
            elsewhere = [d for d in definitions.get(name, ()) if d[1] != path]
            repo = self._repo_of(path)
            local = [d for d in elsewhere if d[2] == repo]
            if name in _GENERIC_ENV_NAMES:
                elsewhere = []
                local = [d for d in local if is_inside(path, os.path.dirname(d[1]))]
                nearest = max((len(os.path.dirname(d[1])) for d in local), default=0)
                local = [d for d in local if len(os.path.dirname(d[1])) == nearest]
            for uid, defined_in, _repo in local or elsewhere:
                self._add(("file", path), ("entity", uid), "USES_ENV",
                          {"env_name": name, "defined_in": defined_in})

    def _repo_of(self, path: str) -> str:
        file = self.files.get(path)
        return (file.repo or file.root) if file else ""

    # -- Environments ------------------------------------------------------

    def _infer_environments(self) -> None:
        for file in self.files.values():
            tf = self._terraform(file.directory) if any(
                r.kind.startswith("tf:") for r in file.resources) else None
            for res in file.resources:
                signals = list(res.signals)
                if file.environment:
                    signals.append((file.environment, "path"))
                if len(res.namespaces) == 1:
                    signals.append(environment_from_name(min(res.namespaces), "namespace"))
                if tf:
                    signals += self._terraform_signals(tf, res)
                res.signals = signals
                res.environment = best_environment(*signals)[0]

        # Shared code runs where its users run. Follow that until nothing changes.
        users = self._users()
        for path, environments in self.used_by.items():
            for res in self.files[path].resources:
                res.signals.append((_worst(environments), "used_by"))
                res.environment = best_environment(*res.signals)[0]
        for _ in range(10):
            changed = False
            for uid, sources in users.items():
                res = self.by_uid[uid]
                worst = _worst(self.by_uid[s].environment for s in sources)
                if worst and (worst, "used_by") not in res.signals:
                    res.signals = [s for s in res.signals if s[1] != "used_by" or s[0] in _DANGER]
                    res.signals.append((worst, "used_by"))
                    previous = [s[0] for s in res.signals if s[1] == "used_by"]
                    res.signals = [s for s in res.signals if s[1] != "used_by"]
                    res.signals.append((_worst(previous), "used_by"))
                    environment = best_environment(*res.signals)[0]
                    changed |= environment != res.environment
                    res.environment = environment
            if not changed:
                break

    def _users(self) -> dict[str, set[str]]:
        """uid -> uids whose environment it runs in: module callers and Helm values."""
        users: dict[str, set[str]] = defaultdict(set)
        charts: dict[str, set[str]] = defaultdict(set)
        for sk, sid, dk, did, rel in self.edges:
            if sk != "resource" or dk != "resource":
                continue
            src = self.by_uid.get(sid)
            if src is None or did not in self.by_uid:
                continue
            if rel == "USES" and src.kind in ("tf:module", "terragrunt:unit"):
                users[did].add(sid)
            elif rel == "CONFIGURES":
                users[did].add(sid)
            elif rel == "BELONGS_TO" and self.by_uid[did].kind == "helm:chart":
                charts[sid].add(did)
        for uid, owners in charts.items():
            users[uid] |= owners
        return users

    def _terraform_signals(self, tf: "_TerraformDir", res: _Resource) -> list[tuple[str, str]]:
        signals = [(tf.environment, "dir")] + tf.possible
        templates = list(res.link.get("env", ()))
        for name in res.link.get("env_locals", ()):
            templates += [t for facts in tf.locals.get(name, ()) for t in facts.get("env", ())]
        for template in templates:
            signals.append((environment_of(tf.resolve(template, certain=True)), "tag"))
            signals += _uncertain(environment_of(tf.resolve(template)))
        if template := res.link.get("cloud_name"):
            res.cloud_name = tf.resolve(template)
            signals.append(environment_from_name(tf.resolve(template, certain=True)))
            signals += _uncertain(environment_from_name(res.cloud_name)[0])
        return signals

    # -- Differences -------------------------------------------------------

    def _diff_edges(self, plan: _Plan) -> None:
        self._infer_value_matches()
        imported = {row[0] for row in self.conn.execute("SELECT uid FROM resource")} - set(self.by_uid)
        virtual = {row[0] for row in self.conn.execute(
            "SELECT path FROM file WHERE path NOT IN (SELECT path FROM file_facts)")}
        wanted = dict(self.edges)
        for row in self.conn.execute(
                "SELECT id, src_kind, src_id, dst_kind, dst_id, rel_type, properties FROM main.edge "
                "WHERE rel_type NOT IN ('CONTAINS', 'DEFINED_IN')"):
            key = tuple(row[1:6])
            props = wanted.pop(key, None)
            if props == row["properties"]:
                continue
            if props is not None:
                plan.add.append((key, props))
            # Edges out of imported resources belong to the importers.
            elif (row["src_kind"] == "resource" and row["src_id"] not in imported) or (
                    row["src_kind"] == "file" and row["src_id"] not in virtual):
                plan.remove.append(row["id"])
        plan.add += wanted.items()

        # Left behind by versions that did not clean up after a deleted resource.
        plan.remove += [row[0] for row in self.conn.execute(
            "SELECT id FROM main.edge WHERE rel_type = 'DEFINED_IN' AND src_kind = 'resource' "
            "AND src_id NOT IN (SELECT uid FROM resource) UNION ALL "
            "SELECT id FROM main.edge WHERE rel_type = 'CONTAINS' AND dst_kind = 'entity' "
            "AND dst_id NOT IN (SELECT uid FROM entity)")]

        used = {key[3] for key in self.edges if key[2] == "technology"}
        mentioned = used | {t for f in self.files.values() for t in f.facts["technologies"]}
        linked = {row[0] for row in self.conn.execute(
            "SELECT DISTINCT dst_id FROM main.edge WHERE dst_kind = 'technology' "
            "AND src_id IN (SELECT uid FROM resource)")} if imported else set()
        stored = [row[0] for row in self.conn.execute("SELECT name FROM technology")]
        plan.technologies = [t for t in stored if t not in mentioned and t not in linked]
        plan.new_technologies = sorted(used.difference(stored))

    def _infer_value_matches(self) -> None:
        """Collect value-match edges without touching the real table.

        infer_value_matches() writes to `edge`. A temporary table of that name
        takes its place, so it needs no write lock and old matches can be dropped.
        """
        from engram.inference.value_match import infer_value_matches
        ddl = self.conn.execute(
            "SELECT sql FROM main.sqlite_master WHERE type = 'table' AND name = 'edge'").fetchone()[0]
        self.conn.execute(re.sub(r"^CREATE TABLE", "CREATE TEMP TABLE", ddl))
        try:
            infer_value_matches(self.conn)
            for row in self.conn.execute(
                    "SELECT src_kind, src_id, dst_kind, dst_id, rel_type, properties FROM temp.edge"):
                self.edges.setdefault(tuple(row[:5]), row["properties"])
        except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            logger.warning("value-match inference failed: %s", exc)
        finally:
            self.conn.execute("DROP TABLE temp.edge")

    def _diff_resources(self, plan: _Plan) -> None:
        for file in self.files.values():
            tiers = []
            for res in file.resources:
                tier = tier_for_environment(res.environment)
                tiers.append(tier)
                found = res.namespaces - {""}
                namespace = min(found) if len(found) == 1 else res.raw_namespace
                properties = json.loads(res.stored[3])
                _set(properties, "cloud_name", res.cloud_name or properties.get("cloud_name"))
                _set(properties, "namespaces", sorted(found) if len(found) > 1 else None)
                new = (namespace, res.environment, tier, json.dumps(properties))
                if new != res.stored:
                    plan.resources.append((*new, res.uid))
            tier = max(tiers or [tier_for_environment(file.environment)], key=_TIER_RANK.__getitem__)
            if tier != file.stored_tier:
                plan.tiers.append((tier, file.path))


def _set(properties: dict, key: str, value: Any) -> None:
    if value:
        properties[key] = value
    else:
        properties.pop(key, None)


def _uncertain(environment: str) -> list[tuple[str, str]]:
    """A value that `-var` or another tfvars file may replace. It can raise the
    alarm but never outranks the directory."""
    if environment in _DANGER:
        return [(environment, "used_by")]
    return [(environment, "weak")] if environment else []


class _TerraformDir:
    """What the files of one module directory say about its variables."""

    def __init__(self) -> None:
        self.locals: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.defaults: dict[str, str] = {}
        self.auto: dict[str, str] = {}
        self.others: list[dict[str, str]] = []          # needs -var-file
        self._declared: list[str] = []
        self._var_file_environments: list[str] = []

    def add(self, facts: dict[str, Any]) -> None:
        for name, value in facts.get("locals", {}).items():
            self.locals[name].append(value)
        self.defaults |= facts.get("vars", {})
        self._declared += facts.get("env", [])
        self._declared += [f"${{local.{n}.env}}" for n in facts.get("env_locals", [])]

    def add_tfvars(self, file: _File, values: dict[str, str], *, certain: bool) -> None:
        if certain:
            self.auto |= values
            return
        self.others.append(values)
        named = environment_of(os.path.basename(file.path)) or environment_of(
            os.path.basename(file.directory))
        self._var_file_environments += [named] + [
            environment_of(v) for k, v in values.items() if is_env_key(k)]

    def resolve(self, template: str, *, certain: bool = False, depth: int = 0) -> str:
        """Fill in variables that can only have one value. With certain=True a
        default does not count, because the caller may override it."""
        def value(m: re.Match[str]) -> str:
            kind, name = m[1], m[2]
            if kind == "local":
                found = {f["value"] for f in self.locals.get(name, ()) if "value" in f}
                return self.resolve(found.pop(), certain=certain, depth=depth + 1) \
                    if len(found) == 1 and depth < 8 else m[0]
            if certain:
                return self.auto.get(name, m[0])
            first = self.auto.get(name, self.defaults.get(name))
            found = {v[name] for v in self.others if name in v} | ({first} if first else set())
            return found.pop() if len(found) == 1 else m[0]
        return _TEMPLATE_RE.sub(value, template)

    @property
    def environment(self) -> str:
        """What the module as a whole declares: state key, default tags, tfvars, locals."""
        texts = [self.resolve(t, certain=True) for t in self._declared]
        texts += [v for k, v in self.auto.items() if is_env_key(k)]
        texts += [self.resolve(f["value"], certain=True) for n, fs in self.locals.items()
                  if is_env_key(n) for f in fs if "value" in f]
        for m in (re.fullmatch(r"\$\{local\.([\w-]+)\.env\}", t) for t in self._declared):
            if m:
                texts += [self.resolve(t, certain=True) for f in self.locals.get(m[1], ())
                          for t in f.get("env", ())]
        found = {environment_of(t) for t in texts if "${" not in t}
        return _worst(found) or next((e for e in sorted(found) if e), "")

    @property
    def possible(self) -> list[tuple[str, str]]:
        """Environments this module may be applied to with -var-file or -var."""
        out = _uncertain(_worst(self._var_file_environments))
        for name, value in self.defaults.items():
            if is_env_key(name) and name not in self.auto:
                out += _uncertain(environment_of(value))
        return out
