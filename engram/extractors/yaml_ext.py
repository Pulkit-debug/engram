"""YAML (and JSON) extractor with first-class Kubernetes detection.

YAML files in DevOps land are mostly:
  * Kubernetes manifests (kind+apiVersion+metadata), plain or as Helm templates
  * kustomizations
  * CloudFormation templates
  * GitHub Actions / GitLab CI workflows
  * Generic config

We special-case Kubernetes because that's where the production-vs-staging
signal lives. Other YAMLs get a 'yaml:document' resource with shallow props.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from pathlib import Path
from typing import Any, Iterator

from engram.extractors.base import (
    BaseExtractor,
    ExtractedEdge,
    ExtractedEntity,
    ExtractedResource,
    ExtractionResult,
    as_dict,
    as_list,
    best_environment,
    environment_from_name,
    environment_from_tags,
    image_edge,
    load_rendered_documents,
    load_yaml_documents,
)
from engram.extractors.gotmpl import UNKNOWN_TEXT
from engram.redact import REDACTED, redact_value


# Where each workload kind keeps its pod spec.
_POD_SPEC_PATHS = {
    "Pod": ("spec",),
    "CronJob": ("spec", "jobTemplate", "spec", "template", "spec"),
}
_WORKLOAD_POD_SPEC = ("spec", "template", "spec")
_CORE_WORKLOADS = frozenset({
    "Pod", "Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "ReplicationController",
    "Job", "CronJob",
})
_CLUSTER_SCOPED = frozenset({
    "Namespace", "Node", "PersistentVolume", "StorageClass", "ClusterRole", "ClusterRoleBinding",
    "CustomResourceDefinition", "IngressClass", "GatewayClass", "PriorityClass", "RuntimeClass",
    "MutatingWebhookConfiguration", "ValidatingWebhookConfiguration", "APIService",
    "ClusterIssuer", "CSIDriver", "VolumeSnapshotClass", "PodSecurityPolicy",
    "ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding", "ClusterSecretStore",
})
# Kinds that create a Secret when applied, and where they put its name.
_SECRET_PROVIDERS = {
    "Certificate": ("spec", "secretName"),
    "ExternalSecret": ("spec", "target", "name"),
    "SealedSecret": ("metadata", "name"),
}
# API groups served by Kubernetes itself; anything else comes from a CRD.
_BUILTIN_GROUP_RE = re.compile(r"^(?:apps|batch|extensions|policy|autoscaling|[\w.-]+\.k8s\.io)$")
_CRD_GROUPS_IN_K8S_IO = frozenset({
    "gateway.networking.k8s.io", "snapshot.storage.k8s.io", "metrics.k8s.io",
})
_REF_KINDS = {
    "secretRef": "Secret", "secretKeyRef": "Secret", "secretKeySelector": "Secret",
    "configMapRef": "ConfigMap", "configMapKeyRef": "ConfigMap",
    "serviceAccountRef": "ServiceAccount", "issuerRef": "Issuer",
    "tokenSecretRef": "Secret", "privateKeySecretRef": "Secret", "apiTokenSecretRef": "Secret",
}

_HOST_KEY_RE = re.compile(
    r"(?:HOST|HOSTNAME|ADDR|ADDRESS|URL|URI|ENDPOINT|ENDPOINTS|SERVER|SERVERS|SERVICE|DSN|BROKERS?)$",
    re.IGNORECASE)
_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST_RE = re.compile(
    rf"(?:(?P<scheme>[a-z][\w+.-]*)://(?:[^/\s@]*@)?)?"
    rf"(?P<host>{_DNS_LABEL}(?:\.{_DNS_LABEL})*)(?P<port>:\d{{2,5}})?(?=[/,;?\s\"']|$)")
_ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*$")


def _is_k8s(doc: Any) -> bool:
    return (isinstance(doc, dict) and isinstance(doc.get("apiVersion"), str)
            and isinstance(doc.get("kind"), str) and bool(doc["apiVersion"])
            and isinstance(doc.get("metadata"), dict)
            # Read by kustomize itself, never sent to a cluster (unlike Flux's Kustomization).
            and not doc["apiVersion"].startswith("kustomize.config.k8s.io/"))


def _is_cloudformation(doc: Any) -> bool:
    """A CloudFormation template has either AWSTemplateFormatVersion or a
    top-level `Resources` dict mapping logical IDs to objects with `Type`.
    """
    if not isinstance(doc, dict):
        return False
    if "AWSTemplateFormatVersion" in doc:
        return True
    return any(isinstance(r, dict) and isinstance(r.get("Type"), str) and "::" in r["Type"]
               for r in as_dict(doc.get("Resources")).values())


def _dig(node: Any, *keys: str) -> Any:
    for key in keys:
        node = as_dict(node).get(key)
    return node


def _walk_dicts(node: Any, budget: int = 5000) -> Iterator[tuple[str, dict]]:
    """(key, dict) for every dict below node. The budget stops alias bombs."""
    stack = [("", node)]
    while stack and budget:
        budget -= 1
        key, cur = stack.pop()
        if isinstance(cur, dict):
            yield key, cur
            stack.extend((str(k), v) for k, v in cur.items() if isinstance(v, (dict, list)))
        elif isinstance(cur, list):
            stack.extend((key, v) for v in cur if isinstance(v, (dict, list)))


class YAMLExtractor(BaseExtractor):
    def extract(self, path: Path, content: str) -> ExtractionResult:
        result = ExtractionResult(file_path=str(path))

        # CloudFormation short-form intrinsics (!Ref) need their own loader.
        if "AWSTemplateFormatVersion" in content or (
                "Resources:" in content and re.search(r"Type:\s*[\"']?[\w-]+::", content)):
            from engram.extractors.cloudformation_ext import CloudFormationExtractor
            cfn = CloudFormationExtractor().extract(path, content)
            if cfn.resources:
                return cfn

        if "{{" in content:
            from engram.extractors.helm_ext import chart_for_template, render_template
            chart = chart_for_template(path)
            if chart is not None:
                self._extract_template(render_template(content, chart), chart, path, result)
                return result
            docs = load_yaml_documents(content)
            if not any(isinstance(d, dict) for d in docs):
                docs = load_yaml_documents(render_template(content, None))
        else:
            docs = load_yaml_documents(content)

        self._extract_documents(docs, path, result)
        return result

    def _extract_template(self, rendered: str, chart: Any, path: Path,
                          result: ExtractionResult) -> None:
        docs = [d for d in load_rendered_documents(rendered)
                if _is_k8s(d) and UNKNOWN_TEXT not in str(d["metadata"].get("name"))]
        self._extract_documents(docs, path, result)
        result.technologies.append("helm")
        for res in result.resources:
            res.properties["helm_chart"] = chart.name
            result.edges.append(ExtractedEdge(
                source_name=res.name, source_kind="resource", source_type=res.kind,
                source_namespace=res.namespace, target_name=chart.name, target_kind="resource",
                target_type="helm:chart", rel_type="BELONGS_TO", scope="chart",
            ))

    def _extract_documents(self, docs: list[Any], path: Path, result: ExtractionResult) -> None:
        for doc in docs:
            if _is_k8s(doc) or (isinstance(doc, dict) and str(doc.get("kind", "")).endswith("List")
                                and isinstance(doc.get("items"), list)):
                if str(doc["kind"]).endswith("List") and isinstance(doc.get("items"), list):
                    items = [i for i in doc["items"] if _is_k8s(i)]
                else:
                    items = [doc]
                for item in items:
                    self._extract_k8s(item, path, result)
            elif _is_kustomization(doc, path):
                _extract_kustomization(doc, path, result)
            elif isinstance(doc, dict) and doc:
                self._extract_generic(doc, path, result)

    # -- Kubernetes ------------------------------------------------------

    def _extract_k8s(self, doc: dict, path: Path, result: ExtractionResult) -> None:
        kind = doc["kind"].strip()
        meta = doc["metadata"]
        name = str(meta.get("name") or meta.get("generateName") or "").strip()
        namespace = "" if kind in _CLUSTER_SCOPED else str(meta.get("namespace") or "").strip()
        if not name or not kind:
            return
        spec = as_dict(doc.get("spec"))
        labels = as_dict(meta.get("labels"))
        annotations = as_dict(meta.get("annotations"))
        rkind = f"k8s:{kind}"

        env, source = best_environment(
            environment_from_tags(labels), environment_from_tags(annotations),
            environment_from_name(namespace, "namespace"),
            # A Namespace called payments-prod is as explicit as a namespace field.
            environment_from_name(name, "namespace" if kind == "Namespace" else "name"),
        )

        props: dict[str, Any] = {"apiVersion": doc["apiVersion"], "labels": labels}
        for k in ("replicas", "serviceName", "selector", "strategy", "schedule",
                  "storageClassName", "type", "clusterIP"):
            if k in spec:
                props[k] = spec[k]
        claims = [str(_dig(c, "metadata", "name")) for c in as_list(spec.get("volumeClaimTemplates"))]
        if claims:
            props["volume_claims"] = claims

        link: dict[str, Any] = {}
        resource = ExtractedResource(
            name=name, kind=rkind, namespace=namespace, environment=env,
            environment_source=source, properties=props, link=link,
            context_snippet=f"{kind}/{name} in {namespace or 'default'}",
        )
        result.resources.append(resource)
        result.technologies.append("kubernetes")

        def edge(target_kind: str, target: Any, via: str, *, ns: str | None = None,
                 rel: str = "DEPENDS_ON") -> None:
            if isinstance(target, str) and target:
                result.edges.append(ExtractedEdge(
                    source_name=name, source_kind="resource", source_type=rkind,
                    source_namespace=namespace, target_name=target, target_kind="resource",
                    target_type=f"k8s:{target_kind}", target_namespace=ns or namespace,
                    rel_type=rel, scope="k8s", properties={"via": via},
                ))

        if namespace:
            edge("Namespace", namespace, "namespace", rel="BELONGS_TO")

        for template, pod in _pod_specs(doc, kind):
            if pod_labels := _string_map(_dig(template, "metadata", "labels")):
                link["pod_labels"] = pod_labels
            self._extract_pod(pod, resource, edge, result)

        self._extract_references(doc, kind, spec, annotations, link, edge)

        if kind in _SECRET_PROVIDERS:
            provided = _dig(doc, *_SECRET_PROVIDERS[kind]) or (name if kind == "ExternalSecret" else "")
            if isinstance(provided, str) and provided:
                link["provides"] = ["k8s:Secret", provided]
        if kind == "CustomResourceDefinition":
            link["defines"] = f"{spec.get('group')}/{_dig(spec, 'names', 'kind')}"
        elif "/" in doc["apiVersion"]:
            group = doc["apiVersion"].split("/", 1)[0]
            if group in _CRD_GROUPS_IN_K8S_IO or not _BUILTIN_GROUP_RE.match(group):
                link["instance_of"] = f"{group}/{kind}"

        if kind in ("ConfigMap", "Secret"):
            self._extract_config_data(doc, kind, resource, edge, result)

    def _extract_references(self, doc: dict, kind: str, spec: dict, annotations: dict,
                            link: dict, edge: Any) -> None:
        """Edges declared outside the pod spec."""
        if kind == "Service":
            if selector := _string_map(spec.get("selector")):
                link["selects"] = selector
        elif kind in ("PodDisruptionBudget", "NetworkPolicy"):
            key = "selector" if kind == "PodDisruptionBudget" else "podSelector"
            if selector := _string_map(_dig(spec, key, "matchLabels")):
                link["selects"] = selector
        elif kind == "Ingress":
            backends = [spec.get("defaultBackend"), spec.get("backend")]
            for rule in as_list(spec.get("rules")):
                backends += [as_dict(p).get("backend") for p in as_list(_dig(rule, "http", "paths"))]
            for backend in backends:
                edge("Service", _dig(backend, "service", "name") or _dig(backend, "serviceName"), "backend")
            for tls in as_list(spec.get("tls")):
                edge("Secret", _dig(tls, "secretName"), "tls")
            edge("IngressClass", spec.get("ingressClassName"), "ingressClassName")
            edge("ClusterIssuer", annotations.get("cert-manager.io/cluster-issuer"), "annotation")
            edge("Issuer", annotations.get("cert-manager.io/issuer"), "annotation")
        elif kind.endswith("Route") and "gateway" in str(doc["apiVersion"]):
            for parent in as_list(spec.get("parentRefs")):
                edge(str(_dig(parent, "kind") or "Gateway"), _dig(parent, "name"), "parentRef",
                     ns=_dig(parent, "namespace"))
            for rule in as_list(spec.get("rules")):
                for ref in as_list(_dig(rule, "backendRefs")):
                    edge(str(_dig(ref, "kind") or "Service"), _dig(ref, "name"), "backendRef",
                         ns=_dig(ref, "namespace"))
        elif kind in ("RoleBinding", "ClusterRoleBinding"):
            role = as_dict(doc.get("roleRef"))
            edge(str(role.get("kind") or "Role"), role.get("name"), "roleRef")
            for subject in as_list(doc.get("subjects")):
                if _dig(subject, "kind") == "ServiceAccount":
                    edge("ServiceAccount", _dig(subject, "name"), "subject",
                         ns=_dig(subject, "namespace"))
        elif kind == "ServiceAccount":
            for key in ("secrets", "imagePullSecrets"):
                for ref in as_list(doc.get(key)):
                    edge("Secret", _dig(ref, "name"), key)
        elif kind == "PersistentVolumeClaim":
            edge("PersistentVolume", spec.get("volumeName"), "volumeName")
            edge("StorageClass", spec.get("storageClassName"), "storageClassName")
        elif kind == "PersistentVolume":
            edge("StorageClass", spec.get("storageClassName"), "storageClassName")
        elif kind in ("MutatingWebhookConfiguration", "ValidatingWebhookConfiguration"):
            for hook in as_list(doc.get("webhooks")):
                svc = as_dict(_dig(hook, "clientConfig", "service"))
                edge("Service", svc.get("name"), "webhook", ns=svc.get("namespace"))
        elif kind == "APIService":
            edge("Service", _dig(spec, "service", "name"), "service",
                 ns=_dig(spec, "service", "namespace"))
        elif kind == "CustomResourceDefinition":
            svc = as_dict(_dig(spec, "conversion", "webhook", "clientConfig", "service"))
            edge("Service", svc.get("name"), "conversion", ns=svc.get("namespace"))
        elif kind == "StatefulSet":
            edge("Service", spec.get("serviceName"), "serviceName")
            for claim in as_list(spec.get("volumeClaimTemplates")):
                edge("StorageClass", _dig(claim, "spec", "storageClassName"), "storageClassName")

        for key in ("scaleTargetRef", "targetRef"):  # HPA, KEDA, VPA
            if ref := as_dict(spec.get(key)):
                edge(str(ref.get("kind") or "Deployment"), ref.get("name"), key)

        if kind not in _CORE_WORKLOADS and "/" in str(doc["apiVersion"]):
            # Custom resources point at things with `somethingRef: {name, kind}`.
            for key, ref in _walk_dicts(spec):
                target_kind = ref.get("kind") or _REF_KINDS.get(key)
                if key.endswith(("Ref", "Refs")) and key not in ("scaleTargetRef", "targetRef") \
                        and isinstance(target_kind, str):
                    edge(target_kind, ref.get("name"), key, ns=_dig(ref, "namespace"))

    def _extract_pod(self, pod: dict, resource: ExtractedResource, edge: Any,
                     result: ExtractionResult) -> None:
        edge("ServiceAccount", pod.get("serviceAccountName") or pod.get("serviceAccount"),
             "serviceAccount")
        edge("PriorityClass", pod.get("priorityClassName"), "priorityClassName")
        for ref in as_list(pod.get("imagePullSecrets")):
            edge("Secret", _dig(ref, "name"), "imagePullSecrets")

        for volume in as_list(pod.get("volumes")):
            for source in [volume, *as_list(_dig(volume, "projected", "sources"))]:
                edge("ConfigMap", _dig(source, "configMap", "name"), "volume")
                edge("Secret", _dig(source, "secret", "secretName") or _dig(source, "secret", "name"),
                     "volume")
            edge("PersistentVolumeClaim", _dig(volume, "persistentVolumeClaim", "claimName"), "volume")
            edge("SecretProviderClass", _dig(volume, "csi", "volumeAttributes", "secretProviderClass"),
                 "volume")

        for container in _containers(pod):
            image = container.get("image")
            if isinstance(image, str) and (e := image_edge(
                    resource.name, resource.kind, image, namespace=resource.namespace)):
                result.technologies.append(e.target_name)
                result.edges.append(e)
            owner = f"{resource.kind}/{resource.namespace}/{resource.name}/{container.get('name', '')}"
            for source in as_list(container.get("envFrom")):
                edge("ConfigMap", _dig(source, "configMapRef", "name"), "envFrom")
                edge("Secret", _dig(source, "secretRef", "name"), "envFrom")
            for item in as_list(container.get("env")):
                self._extract_env(item, owner, resource, edge, result)
            for port in as_list(container.get("ports")):
                if isinstance(number := _dig(port, "containerPort"), int):
                    result.entities.append(ExtractedEntity(
                        name=str(number), entity_type="port", value=str(number),
                        context_snippet=resource.context_snippet))

    def _extract_env(self, item: Any, owner: str, resource: ExtractedResource, edge: Any,
                     result: ExtractionResult) -> None:
        name = _dig(item, "name")
        if not isinstance(name, str) or not name:
            return
        value, entity_type = item.get("value"), "env_var"
        if isinstance(item.get("valueFrom"), dict):
            source = item["valueFrom"]
            secret, config = as_dict(source.get("secretKeyRef")), as_dict(source.get("configMapKeyRef"))
            edge("Secret", secret.get("name"), "env")
            edge("ConfigMap", config.get("name"), "env")
            entity_type = "env_ref"
            if secret or config:
                ref = secret or config
                value = f"{'secret' if secret else 'configmap'}:{ref.get('name')}/{ref.get('key')}"
            else:
                value = str(_dig(source, "fieldRef", "fieldPath") or "")
        elif value is None or value == "":
            entity_type = "env_ref"
        text = "" if value is None else str(value)
        result.entities.append(ExtractedEntity(
            name=name, entity_type=entity_type, value=text, owner=owner,
            context_snippet=resource.context_snippet))
        result.edges.append(ExtractedEdge(
            source_name=resource.name, source_kind="resource", source_type=resource.kind,
            source_namespace=resource.namespace, target_name=name, target_kind="entity",
            target_type=entity_type, target_namespace=owner, rel_type="USES_ENV"))
        if entity_type == "env_var":
            _service_edges(name, text, edge)

    def _extract_config_data(self, doc: dict, kind: str, resource: ExtractedResource,
                             edge: Any, result: ExtractionResult) -> None:
        """Keys of a ConfigMap or Secret. They define env vars for whoever uses envFrom.
        A Secret's values never leave this function, except the host of a URL."""
        for field in ("data", "stringData"):
            for key, raw in as_dict(doc.get(field)).items():
                if not isinstance(key, str) or not _ENV_KEY_RE.match(key):
                    continue
                value = "" if raw is None else str(raw)
                if kind == "Secret":
                    value = _secret_host(value, encoded=field == "data")
                elif "\n" in value.strip():
                    value = ""  # a whole config file, not a setting
                result.entities.append(ExtractedEntity(
                    name=key, entity_type="env_var", value=value,
                    owner=f"{resource.kind}/{resource.namespace}/{resource.name}",
                    context_snippet=resource.context_snippet))
                _service_edges(key, value, edge)

    # -- Generic YAML ----------------------------------------------------

    def _extract_generic(self, doc: dict, path: Path, result: ExtractionResult) -> None:
        # Detect GitHub Actions workflow.
        if "on" in doc and isinstance(doc.get("jobs"), dict):
            self._extract_github_actions(doc, path, result)
            return

        # Detect GitLab CI.
        if path.name.startswith(".gitlab-ci") or (
                any(k in doc for k in ("stages", "default", "include"))
                and any("script" in v for v in doc.values() if isinstance(v, dict))):
            self._extract_gitlab_ci(doc, path, result)
            return

        # Otherwise, treat as a generic config doc.
        result.resources.append(ExtractedResource(
            name=path.stem,
            kind="yaml:document",
            properties={"top_level_keys": sorted(map(str, doc))[:20]},
            context_snippet=f"YAML at {path.name}",
        ))

    def _extract_github_actions(self, doc: dict, path: Path, result: ExtractionResult) -> None:
        name = str(doc.get("name") or path.stem)
        on = doc["on"]
        ci = _Pipeline(name, "gha:workflow", "gha:job", path, result)
        ci.add({"triggers": [str(t) for t in on] if isinstance(on, (dict, list)) else [str(on)]})
        result.technologies.append("github-actions")
        ci.variables(doc.get("env"))
        for job_id, job in as_dict(doc["jobs"]).items():
            if not isinstance(job, dict):
                continue
            needs = job.get("needs") or []
            needs = [str(n) for n in ([needs] if isinstance(needs, str) else as_list(needs))]
            props = {"runs_on": job["runs-on"]} if job.get("runs-on") else {}
            # `environment: production` is a deployment gate, so it says where this job goes.
            ci.add_job(str(job_id), job, needs, {**props, "needs": needs})
            ci.image(str(job_id), job.get("container"))
            for service in as_dict(job.get("services")).values():
                ci.image(str(job_id), service)
            ci.calls(str(job_id), job.get("uses"))
            ci.variables(job.get("env"))
            for step in as_list(job.get("steps")):
                ci.variables(as_dict(step).get("env"))
        # Values that come from the repository's settings, not from this file.
        for ref in dict.fromkeys(_GHA_SECRET_RE.findall(json.dumps(doc, default=str))):
            ci.reference(ref)

    def _extract_gitlab_ci(self, doc: dict, path: Path, result: ExtractionResult) -> None:
        name = path.stem.lstrip(".")
        ci = _Pipeline(name, "gitlab-ci:pipeline", "gitlab-ci:job", path, result)
        ci.add({"stages": as_list(doc.get("stages"))})
        result.technologies.append("gitlab-ci")
        ci.variables(doc.get("variables"))
        default_image = as_dict(doc.get("default")).get("image") or doc.get("image")
        includes = doc.get("include") or []
        for item in includes if isinstance(includes, list) else [includes]:
            ci.calls("", item.get("local") if isinstance(item, dict) else item)
        for job_id, job in doc.items():
            if not isinstance(job, dict) or str(job_id).startswith(".") \
                    or not any(k in job for k in ("script", "trigger", "extends")):
                continue
            needs = [_dig(n, "job") if isinstance(n, dict) else n
                     for n in as_list(job.get("needs")) + as_list(job.get("dependencies"))]
            ci.add_job(str(job_id), job, [n for n in needs if isinstance(n, str)],
                       {"stage": job["stage"]} if job.get("stage") else {})
            ci.image(str(job_id), job.get("image") or default_image)
            for service in as_list(job.get("services")):
                ci.image(str(job_id), service)
            ci.variables(job.get("variables"))


_GHA_SECRET_RE = re.compile(r"\$\{\{[^}]*?\b(?:secrets|vars)\.([A-Za-z_]\w*)")


class _Pipeline:
    """The parts GitHub Actions and GitLab CI have in common."""

    def __init__(self, name: str, kind: str, job_kind: str, path: Path,
                 result: ExtractionResult) -> None:
        self.name, self.kind, self.job_kind, self.path, self.result = name, kind, job_kind, path, result

    def add(self, properties: dict[str, Any]) -> None:
        self.result.resources.append(ExtractedResource(
            name=self.name, kind=self.kind, properties=properties,
            context_snippet=f"pipeline {self.name} in {self.path.name}"))

    def add_job(self, job_id: str, job: dict, needs: list[str], properties: dict[str, Any]) -> None:
        target = job.get("environment")
        target = _dig(target, "name") if isinstance(target, dict) else target
        env, source = environment_from_tags({"environment": target})
        self.result.resources.append(ExtractedResource(
            name=job_id, kind=self.job_kind, environment=env, environment_source=source,
            properties=properties, context_snippet=f"job {job_id} in {self.path.name}"))
        self._edge(job_id, self.name, self.kind, "BELONGS_TO")
        for need in needs:
            self._edge(job_id, need, self.job_kind, "DEPENDS_ON")

    def calls(self, job_id: str, target: Any) -> None:
        """A reusable workflow or included file. Paths count from the repository root."""
        if isinstance(target, str) and "://" not in target and re.search(r"^\.?/?[^@]+\.ya?ml$", target):
            self._edge(job_id, "${get_repo_root()}/" + target.removeprefix("./").lstrip("/"),
                       self.kind, "DEPENDS_ON", scope="path")

    def image(self, job_id: str, image: Any) -> None:
        if isinstance(image, dict):
            image = image.get("image") or image.get("name")
        if isinstance(image, str) and (e := image_edge(job_id, self.job_kind, image)):
            self.result.edges.append(e)

    def variables(self, env: Any) -> None:
        for name, value in as_dict(env).items():
            if isinstance(value, dict):         # GitLab: {value: ..., description: ...}
                value = value.get("value")
            self.result.entities.append(ExtractedEntity(
                name=str(name), entity_type="env_var", value="" if value is None else str(value),
                context_snippet=f"set in {self.path.name}"))

    def reference(self, name: str) -> None:
        self.result.entities.append(ExtractedEntity(
            name=name, entity_type="env_ref", context_snippet=f"used in {self.path.name}"))

    def _edge(self, job_id: str, target: str, target_type: str, rel: str, scope: str = "file") -> None:
        self.result.edges.append(ExtractedEdge(
            source_name=job_id or self.name, source_kind="resource",
            source_type=self.job_kind if job_id else self.kind,
            target_name=target, target_kind="resource", target_type=target_type,
            rel_type=rel, scope=scope))


class JsonExtractor(YAMLExtractor):
    """Kubernetes manifests and CloudFormation templates written as JSON.
    Every other .json file is somebody else's config, so it is not indexed."""

    def accepts(self, content: str) -> bool:
        return "AWSTemplateFormatVersion" in content or bool(
            re.search(r'"Type"\s*:\s*"[\w-]+::', content)
            or ('"apiVersion"' in content and re.search(r'"kind"\s*:\s*"', content)))

    def extract(self, path: Path, content: str) -> ExtractionResult:
        try:
            doc = json.loads(content)
        except (ValueError, RecursionError):
            return super().extract(path, content)  # .template files may be YAML
        if _is_cloudformation(doc):
            from engram.extractors.cloudformation_ext import CloudFormationExtractor
            return CloudFormationExtractor().extract(path, content)
        result = ExtractionResult(file_path=str(path))
        if isinstance(doc, dict) and "kind" in doc and "apiVersion" in doc:
            self._extract_documents([doc], path, result)
        return result


# ---------------------------------------------------------------------------
# Kubernetes helpers.
# ---------------------------------------------------------------------------

def _string_map(value: Any) -> dict[str, str]:
    return {str(k): str(v) for k, v in as_dict(value).items() if isinstance(v, (str, int, float, bool))}


def _containers(pod: dict) -> list[dict]:
    return [c for key in ("initContainers", "containers", "ephemeralContainers")
            for c in as_list(pod.get(key)) if isinstance(c, dict)]


def _pod_specs(doc: dict, kind: str) -> list[tuple[dict, dict]]:
    """(template, pod spec) pairs. The template carries the pod's labels."""
    if kind in _CORE_WORKLOADS:
        keys = _POD_SPEC_PATHS.get(kind, _WORKLOAD_POD_SPEC)
        template = doc if kind == "Pod" else as_dict(_dig(doc, *keys[:-1]))
        return [(template, as_dict(_dig(doc, *keys)))]
    if "/" not in str(doc["apiVersion"]) or kind == "CustomResourceDefinition":
        return []
    # Rollout, Knative Service, Prometheus, ...: look for anything with containers.
    out: list[tuple[dict, dict]] = []
    for _key, node in _walk_dicts(doc.get("spec")):
        if isinstance(node.get("containers"), list):
            out.append(({}, node))
        elif isinstance(_dig(node, "spec", "containers"), list) and "metadata" in node:
            out.append((node, {}))
    return out


def _secret_host(value: str, *, encoded: bool) -> str:
    """What may be kept of a Secret value: scheme and host of a URL, else nothing."""
    if encoded:
        try:
            value = base64.b64decode(value, validate=True).decode("utf-8")
        except (binascii.Error, ValueError):
            return REDACTED
    # The password may itself contain @ or /, so take the host after the last @.
    m = re.match(r"([a-z][\w+.-]*)://(?:.*@)?([\w.-]+(?::\d+)?)", value.strip(), re.IGNORECASE)
    return f"{m[1]}://{m[2]}" if m else REDACTED


def _service_edges(name: str, value: str, edge: Any) -> None:
    """`CART_ADDR=redis-cart:6379` is a dependency on the Service redis-cart."""
    if not value or len(value) > 2000 or redact_value(name, value) == REDACTED:
        return
    for m in _HOST_RE.finditer(value):
        if m.start() and value[m.start() - 1] not in " ,;\"'=":
            continue
        labels = m["host"].split(".")
        qualified = len(labels) >= 3 and labels[2] == "svc"
        if not qualified and (len(labels) > 2 or not (m["scheme"] or m["port"] or _HOST_KEY_RE.search(name))):
            continue
        if labels[0].isdigit():
            continue
        edge("Service", labels[0], "address", ns=labels[1] if len(labels) > 1 else None)


# ---------------------------------------------------------------------------
# Kustomize.
# ---------------------------------------------------------------------------

def _is_kustomization(doc: Any, path: Path) -> bool:
    return isinstance(doc, dict) and (
        path.name.lower() in ("kustomization.yaml", "kustomization.yml", "kustomization")
        or "kustomize.config.k8s.io" in str(doc.get("apiVersion")))


def _extract_kustomization(doc: dict, path: Path, result: ExtractionResult) -> None:
    name, kind = path.parent.name, "kustomize:kustomization"
    namespace = str(doc.get("namespace") or "")
    labels = dict(as_dict(doc.get("commonLabels")))
    for item in as_list(doc.get("labels")):
        labels |= as_dict(_dig(item, "pairs"))
    env, source = best_environment(
        environment_from_tags(labels), environment_from_name(namespace, "namespace"),
        environment_from_name(f"{doc.get('namePrefix') or ''} {doc.get('nameSuffix') or ''}"))
    includes = [i for key in ("resources", "bases", "components", "crds")
                for i in as_list(doc.get(key)) if isinstance(i, str) and "://" not in i]
    # A patch file names the resource it changes, so it belongs to this overlay too.
    patches = as_list(doc.get("patchesStrategicMerge")) + [
        as_dict(p).get("path") for p in as_list(doc.get("patches"))]
    includes += [p for p in patches if isinstance(p, str) and re.fullmatch(r"[^\n]+\.ya?ml", p)]
    result.link["kustomize"] = {
        "namespace": namespace, "includes": includes, "env": env,
        "prefix": str(doc.get("namePrefix") or ""), "suffix": str(doc.get("nameSuffix") or ""),
    }
    result.technologies.append("kustomize")
    result.resources.append(ExtractedResource(
        name=name, kind=kind, namespace=namespace, environment=env, environment_source=source,
        properties={"includes": includes},
        context_snippet=f"kustomization in {path.parent.name}/",
    ))
    for key, target in (("configMapGenerator", "ConfigMap"), ("secretGenerator", "Secret")):
        for generator in as_list(doc.get(key)):
            generated = _dig(generator, "name")
            if not isinstance(generated, str) or not generated:
                continue
            owner = str(_dig(generator, "namespace") or namespace)
            result.resources.append(ExtractedResource(
                name=generated, kind=f"k8s:{target}", namespace=owner,
                environment=env, environment_source=source,
                properties={"generated_by": key},
                context_snippet=f"{target}/{generated} generated by kustomize",
            ))
            for literal in as_list(_dig(generator, "literals")):
                k, sep, v = str(literal).partition("=")
                if sep and _ENV_KEY_RE.match(k):
                    result.entities.append(ExtractedEntity(
                        name=k, entity_type="env_var", owner=f"k8s:{target}/{owner}/{generated}",
                        value=_secret_host(v, encoded=False) if target == "Secret" else v,
                        context_snippet=f"{target}/{generated} generated by kustomize"))
