"""Discover the live objects of a Kubernetes cluster through `kubectl`.

They get the same (kind, name, namespace) as objects read from YAML manifests, so
the two can be compared. Only metadata and a few spec fields are kept. Object
data, environment variables and annotations are not: `kubectl apply` copies whole
Secrets into an annotation.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Iterable, Iterator

from engram.cloud.common import (
    CliError,
    CloudImportStats,
    CloudResource,
    Importer,
    Listing,
    check_argument,
    dig,
    find_cli,
    rows,
    run_cli,
    unknown_kind,
)
from engram.safety.blast_radius import infer_environment_from_path

# Kind -> (kubectl short name, or "" if there is none; whether it lives in a namespace).
KINDS: dict[str, tuple[str, bool]] = {
    "Deployment": ("deploy", True), "StatefulSet": ("sts", True), "DaemonSet": ("ds", True),
    "ReplicaSet": ("rs", True), "Pod": ("po", True), "Service": ("svc", True),
    "ConfigMap": ("cm", True), "Secret": ("", True), "Ingress": ("ing", True),
    "Job": ("", True), "CronJob": ("cj", True), "ServiceAccount": ("sa", True),
    "Role": ("", True), "RoleBinding": ("", True), "ClusterRole": ("", False),
    "ClusterRoleBinding": ("", False), "PersistentVolume": ("pv", False),
    "PersistentVolumeClaim": ("pvc", True), "StorageClass": ("sc", False),
    "HorizontalPodAutoscaler": ("hpa", True), "NetworkPolicy": ("netpol", True),
}
_SYSTEM_NAMESPACES = frozenset({"kube-system", "kube-public", "kube-node-lease", "gmp-system",
                                "gke-managed-system", "amazon-cloudwatch"})
_KEPT_SPEC = ("replicas", "selector", "strategy", "type", "clusterIP", "storageClassName",
              "serviceAccountName", "schedule")


class Cluster(Importer):
    source = "kubectl"
    technology = "kubernetes"
    tags_key = "labels"

    def __init__(self, conn: sqlite3.Connection, stats: CloudImportStats, *, cli: str,
                 context: str | None, namespace: str | None) -> None:
        super().__init__(conn, stats)
        self.cli = cli
        self.namespace = namespace or ""
        self.context = context or self._current_context()
        stats.scope = f"context {self.context or '(in-cluster)'}"

    def _current_context(self) -> str:
        try:
            return run_cli([self.cli, "config", "current-context"], "config current-context").strip()
        except CliError:               # inside a pod there is no kubeconfig, and get still works
            return ""

    def scope(self, resource: CloudResource) -> dict[str, str]:
        return {"context": self.context or "in-cluster"}

    def file_path(self, service: str, resource: CloudResource) -> str:
        # Cluster-scoped objects sit beside the namespaces, not in one.
        return f"kube://{self.context or 'in-cluster'}/{resource.location}"

    def file_name(self, service: str, path: str) -> str:
        return f"cluster:{path.split('://', 1)[1]}"

    def scan_path(self, service: str, listing: Listing) -> str:
        return f"kube://{self.context or 'in-cluster'}/{self.namespace or '*'}"

    def covers(self, service: str, listing: Listing, file_path: str, location: str) -> bool:
        if file_path.rpartition("/")[0] != f"kube://{self.context or 'in-cluster'}":
            return False
        namespaced = KINDS[service][1]
        return not namespaced or not self.namespace or location == self.namespace

    def get(self, kind: str) -> list[dict]:
        argv = [self.cli, "get", kind, "-o", "json", "--request-timeout=60s"]
        if self.context:
            argv += ["--context", self.context]
        if KINDS[kind][1]:
            argv += ["-n", self.namespace] if self.namespace else ["--all-namespaces"]
        return rows(self.json(argv, f"get {kind}"), "items")


def import_cluster(
    conn: sqlite3.Connection,
    *,
    context: str | None = None,
    namespace: str | None = None,
    kinds: Iterable[str] | None = None,
    kubectl: str = "kubectl",
) -> CloudImportStats:
    """Import live objects: from the current context, all namespaces and all KINDS by default."""
    stats = CloudImportStats()
    wanted = []
    for given in kinds or KINDS:
        kind = canonical_kind(given)
        if kind:
            wanted.append(kind)
        else:
            stats.errors.append((given, unknown_kind(given, KINDS)))
    try:
        cli = find_cli(kubectl, "kubectl not found. Install it: https://kubernetes.io/docs/tasks/tools/")
        for value, what in ((context, "--context"), (namespace, "--namespace")):
            if value:
                check_argument(value, what, cli)
        cluster = Cluster(conn, stats, cli=cli, context=context, namespace=namespace)
        cluster.run({k: (Listing((f"k8s:{k}",), _loader(k)),) for k in KINDS}, wanted)
    except CliError as exc:
        stats.errors.append(("kubectl", str(exc)))
    return stats


def canonical_kind(word: str) -> str:
    """The Kind behind `pods`, `deploy` or `NetworkPolicies`; '' if it is not one of KINDS."""
    asked = word.strip().lower()
    for kind, (short, _) in KINDS.items():
        name = kind.lower()
        plural = name[:-1] + "ies" if name.endswith("y") else name + ("es" if name[-1] in "sx" else "s")
        if asked in (name, plural, short):
            return kind
    return ""


def _loader(kind: str):
    def load(cluster: Cluster) -> Iterator[CloudResource]:
        yield from cluster.each(cluster.get(kind), lambda item: _object(cluster, kind, item))
    return load


def _object(cluster: Cluster, kind: str, item: dict) -> CloudResource:
    meta, spec = item["metadata"], dig(item, "spec", {})
    name, namespace = meta["name"], dig(meta, "namespace")
    labels = dig(meta, "labels", {})
    annotations = dig(meta, "annotations", {})
    owners = [f"{dig(o, 'kind')}/{dig(o, 'name')}" for o in rows(meta, "ownerReferences")]
    release = annotations.get("meta.helm.sh/release-name", "")
    return CloudResource(
        f"k8s:{kind}", name, namespace, tags=labels, images=_images(spec),
        managed_by=f"Helm release {release}" if release else "",
        ids={"hostnames": _hostnames(kind, name, namespace, item)},
        props={"creation_timestamp": dig(meta, "creationTimestamp"),
               "owner": owners[0] if owners else "", "images": _images(spec),
               "data_keys": sorted(dig(item, "data", {})) if kind in ("Secret", "ConfigMap") else "",
               **{k: spec[k] for k in _KEPT_SPEC if k in spec}},
        fallback_env=infer_environment_from_path(namespace)
        or infer_environment_from_path(cluster.context),
        auto_created=bool(owners) or namespace in _SYSTEM_NAMESPACES or _built_in(kind, name, namespace))


def _built_in(kind: str, name: str, namespace: str) -> bool:
    return (name.startswith(("system:", "kubeadm:", "eks:", "gke-", "aks-"))
            or (kind, name) in (("ServiceAccount", "default"), ("ConfigMap", "kube-root-ca.crt"))
            or (kind, name, namespace) == ("Service", "kubernetes", "default")
            or kind in ("ClusterRole", "ClusterRoleBinding")
            and name in ("cluster-admin", "admin", "edit", "view"))


def _hostnames(kind: str, name: str, namespace: str, item: dict) -> list[str]:
    found: list[Any] = []
    if kind == "Service":
        found = [f"{name}.{namespace}.svc.cluster.local", f"{name}.{namespace}.svc"]
    if kind in ("Service", "Ingress"):
        found += [dig(i, "hostname") for i in rows(item, "status.loadBalancer.ingress")]
        found += [dig(r, "host") for r in rows(item, "spec.rules")]
    return [h for h in found if h]


def _images(spec: Any) -> list[str]:
    """Images of a pod, a workload or a CronJob."""
    images = []
    for path in ("", "template.spec.", "jobTemplate.spec.template.spec."):
        for group in ("initContainers", "containers"):
            images += [dig(c, "image") for c in rows(spec, path + group)]
    return list(dict.fromkeys(i for i in images if i))
