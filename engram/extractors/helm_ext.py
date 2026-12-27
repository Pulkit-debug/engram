"""Helm chart extractor.

A Helm chart is a directory: Chart.yaml + values.yaml + templates/*.
Chart.yaml becomes one helm:chart Resource and each values file one helm:values
Resource. Templates are read by the YAMLExtractor after render_template() has
filled in the chart's own default values.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from engram.extractors import gotmpl
from engram.extractors.base import (
    BaseExtractor,
    ExtractedEdge,
    ExtractedEntity,
    ExtractedResource,
    ExtractionResult,
    as_dict,
    as_list,
    load_yaml_documents,
)


# ---------------------------------------------------------------------------
# Charts and templates.
# ---------------------------------------------------------------------------

@dataclass
class Chart:
    name: str
    meta: dict[str, Any] = field(default_factory=dict)
    values: dict[str, Any] = field(default_factory=dict)
    defines: dict[str, Any] = field(default_factory=dict)
    # Hash of everything a template's rendering depends on besides the template.
    fingerprint: str = ""


_CHART_FILES = ("Chart.yaml", "Chart.yml", "Chart.template.yaml")
_charts: dict[Path, Chart | None] = {}


def clear_chart_cache() -> None:
    _charts.clear()


def chart_for_template(path: Path) -> Chart | None:
    """The chart a file under templates/ belongs to, or None."""
    for parent in path.parents:
        if parent.name == "templates" and (chart := _load_chart(parent.parent)):
            return chart
    return None


def _load_chart(root: Path) -> Chart | None:
    if root in _charts:
        return _charts[root]
    chart = None
    meta_file = next((root / f for f in _CHART_FILES if (root / f).is_file()), None)
    # A chart whose Chart.yaml is generated at build time still has these two.
    if meta_file or ((root / "values.yaml").is_file() and (root / "templates/_helpers.tpl").is_file()):
        digest = hashlib.sha256()

        def read(file: Path | None) -> str:
            try:
                raw = file.read_bytes() if file else b""
            except OSError:
                raw = b""
            digest.update(raw + b"\0")
            return raw.decode("utf-8-sig", errors="ignore").replace("\r\n", "\n")

        meta = as_dict(next(iter(load_yaml_documents(read(meta_file))), None))
        values = as_dict(next(iter(load_yaml_documents(read(root / "values.yaml"))), None))
        chart = Chart(name=str(meta.get("name") or root.name), meta=meta, values=values)
        # Vendored library charts come first so the chart's own helpers win.
        helpers = [*sorted(root.glob("charts/*/templates/**/*.tpl")),
                   *sorted(root.glob("templates/**/*.tpl"))]
        for helper in helpers:
            try:
                chart.defines |= gotmpl.parse(read(helper))[1]
            except (gotmpl.TemplateError, RecursionError):
                continue
        chart.fingerprint = digest.hexdigest()
    _charts[root] = chart
    return chart


def render_template(content: str, chart: Chart | None) -> str:
    """The template with the chart's defaults filled in; '' if it cannot be read."""
    chart = chart or Chart(name="release")
    release = {"Name": chart.name, "Namespace": "", "Service": "Helm", "IsInstall": True,
               "IsUpgrade": False, "Revision": 1}
    dot = {
        "Values": chart.values, "Release": release,
        "Chart": {k[:1].upper() + k[1:]: v for k, v in chart.meta.items() if isinstance(k, str)}
        | {"Name": chart.name},
        "Capabilities": gotmpl.UNKNOWN, "Files": gotmpl.UNKNOWN,
        "Template": {"Name": "template", "BasePath": "templates"},
    }

    def missing(name: str) -> Any:
        """Helpers from a library chart that is not vendored follow a convention."""
        last = name.rsplit(".", 1)[-1].lower()
        if last.endswith("labels"):
            return f"app.kubernetes.io/name: {chart.name}\napp.kubernetes.io/instance: {chart.name}"
        if last in ("fullname", "name", "serviceaccountname"):
            return chart.name
        return "" if last == "namespace" else gotmpl.UNKNOWN

    try:
        nodes, defines = gotmpl.parse(content)
        return gotmpl.Renderer(chart.defines | defines, missing).render(nodes, dot)
    except (gotmpl.TemplateError, RecursionError):
        return ""


# ---------------------------------------------------------------------------
# Extractors.
# ---------------------------------------------------------------------------

class HelmChartExtractor(BaseExtractor):
    """Triggered on Chart.yaml only."""

    def extract(self, path: Path, content: str) -> ExtractionResult:
        result = ExtractionResult(file_path=str(path))
        result.technologies.append("helm")
        doc = as_dict(next(iter(load_yaml_documents(content)), None))
        if not doc:
            return result

        name = str(doc.get("name") or path.parent.name)
        chart_version = str(doc.get("version") or "")
        props: dict[str, Any] = {
            "version": chart_version,
            "appVersion": str(doc.get("appVersion") or ""),
            "type": str(doc.get("type") or "application"),
            "apiVersion": doc.get("apiVersion"),
            "description": doc.get("description"),
        }
        result.resources.append(ExtractedResource(
            name=name, kind="helm:chart",
            properties=props,
            context_snippet=f"Helm chart {name} v{chart_version}",
        ))

        # dependencies: a chart in this repo if there is one, else a technology.
        for dep in as_list(doc.get("dependencies")):
            dep = as_dict(dep)
            dep_name = str(dep.get("name") or "")
            if not dep_name:
                continue
            repository = str(dep.get("repository") or "")
            result.edges.append(ExtractedEdge(
                source_name=name, source_kind="resource", source_type="helm:chart",
                target_name=dep_name, target_kind="resource", target_type="helm:chart",
                target_namespace=repository.removeprefix("file://") if repository.startswith("file://") else "",
                rel_type="DEPENDS_ON", scope="chart", fallback=dep_name.lower(),
                properties={
                    "version": str(dep.get("version") or ""),
                    "repository": repository,
                    "condition": str(dep.get("condition") or ""),
                },
            ))
        return result


_ENDPOINT_RE = re.compile(r"://|^arn:|(?:[a-z0-9-]+\.){2,}[a-z]{2,}", re.IGNORECASE)


class HelmValuesExtractor(BaseExtractor):
    """Triggered on values.yaml / values-*.yaml.

    One helm:values resource, plus the settings that tie a release to something
    else: UPPER_CASE env vars, and any URL, hostname or ARN.
    """

    def extract(self, path: Path, content: str) -> ExtractionResult:
        result = ExtractionResult(file_path=str(path))
        doc = as_dict(next(iter(load_yaml_documents(content)), None))
        if not doc:
            return result

        # Chart name = parent directory name (Helm convention).
        name = f"{path.parent.name}/{path.stem}"
        result.resources.append(ExtractedResource(
            name=name, kind="helm:values",
            properties={"top_level_keys": sorted(map(str, doc))[:20]},
            context_snippet=f"Helm values in {path.name}",
        ))
        result.edges.append(ExtractedEdge(
            source_name=name, source_kind="resource", source_type="helm:values",
            target_name="", target_kind="resource", target_type="helm:chart",
            rel_type="CONFIGURES", scope="chart",
        ))
        for key, value in _leaves(doc):
            leaf = key.rsplit(".", 1)[-1]
            if re.fullmatch(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+", leaf):
                result.entities.append(ExtractedEntity(
                    name=leaf, entity_type="env_var", value=value, owner=key,
                    context_snippet=f"{key} in {path.name}"))
            elif len(value) <= 500 and _ENDPOINT_RE.search(value):
                result.entities.append(ExtractedEntity(
                    name=key, entity_type="config_value", value=value,
                    context_snippet=f"set in {path.name}"))
        return result


def _leaves(doc: dict) -> list[tuple[str, str]]:
    """(dotted.key, value) for scalar leaves; `{name: X, value: Y}` items count as X."""
    out: list[tuple[str, str]] = []
    stack: list[tuple[str, Any]] = [("", doc)]
    for _ in range(5000):
        if not stack:
            break
        key, node = stack.pop()
        if isinstance(node, dict):
            if isinstance(node.get("name"), str) and isinstance(node.get("value"), (str, int, float)):
                out.append((f"{key}.{node['name']}", str(node["value"])))
                continue
            stack.extend((f"{key}.{k}" if key else str(k), v) for k, v in reversed(node.items()))
        elif isinstance(node, list):
            stack.extend((key, v) for v in reversed(node))
        elif node is not None:
            out.append((key, str(node)))
    return out
