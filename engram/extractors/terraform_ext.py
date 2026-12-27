"""Terraform and Terragrunt extractor.

Built on the small HCL reader in hcl.py; no tree-sitter and no terraform binary.

Emits:
  * tf:<resource_type>       one per `resource "<type>" "<name>" {}`
  * tf:data:<type>           one per `data "<type>" "<name>" {}`
  * tf:module                one per `module "<name>" {}`
  * terragrunt:unit          one per terragrunt.hcl that deploys something
  * `variable` entities for variable defaults and .tfvars values
  * Edges:
      - DEPENDS_ON for depends_on and for every reference in an expression
      - USES from a module call to the resources in its local source directory

A Terraform module is a directory, so references are left to the linker with
scope "dir". So are locals, variables and default tags, which may be declared in
a neighbouring file; what this file knows about them goes into `result.link`.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from engram.extractors import hcl
from engram.extractors.base import (
    BaseExtractor,
    ExtractedEdge,
    ExtractedEntity,
    ExtractedResource,
    ExtractionResult,
    best_environment,
    environment_from_name,
    environment_from_tags,
    environment_of,
    is_env_key,
)
from engram.redact import redact_value


_REFERENCE_RE = re.compile(r"(?<![\w.-])(data\.)?([A-Za-z][\w-]*)\.([A-Za-z_][\w-]*)")
_VAR_OR_LOCAL_RE = re.compile(r"(?:var|local)\.[A-Za-z_][\w-]*")

# Objects that hold a resource's tags, whichever provider it belongs to.
_TAG_ATTRS = ("tags", "tags_all", "labels", "user_labels", "resource_labels")

# Attributes that name the real-world object, beyond `<last words of the type>_name`.
_NAME_ATTRS = {
    "aws_s3_bucket": ("bucket",),
    "aws_acm_certificate": ("domain_name",),
    "aws_ecs_task_definition": ("family",),
    "aws_docdb_cluster_instance": ("identifier",),
    "aws_db_instance": ("identifier",),
    "aws_rds_cluster": ("cluster_identifier",),
    "aws_kms_alias": ("name",),
}
# Here `name` is the database inside the server, not the server.
_NAME_IS_NOT_IDENTITY = frozenset({"aws_db_instance", "aws_rds_cluster"})


class TerraformExtractor(BaseExtractor):
    def extract(self, path: Path, content: str) -> ExtractionResult:
        result = ExtractionResult(file_path=str(path))
        if path.name == ".terraform.lock.hcl":
            return result
        root = hcl.parse(content)

        if path.name in ("terragrunt.hcl", "terragrunt.stack.hcl"):
            self._emit_terragrunt(root, path, result)
            return result

        result.technologies.append("terraform")
        facts: dict[str, Any] = {}
        if path.name.endswith(".tfvars"):
            self._emit_tfvars(root, path, facts, result)
        for block in root.blocks:
            labels = block.labels
            if block.type == "resource" and len(labels) == 2:
                self._emit_resource(labels[0], labels[1], block, path, result)
            elif block.type == "data" and len(labels) == 2:
                self._emit_data(labels[0], labels[1], block, path, result)
            elif block.type == "module" and len(labels) == 1:
                self._emit_module(labels[0], block, path, result)
            elif block.type == "provider" and len(labels) == 1:
                result.technologies.append(labels[0])
                if tags := block.child("default_tags"):
                    _add_dir_environment(facts, tags.attrs.get("tags", ""))
            elif block.type == "variable" and len(labels) == 1:
                self._emit_variable(labels[0], block, path, facts, result)
            elif block.type == "locals":
                for name, expr in block.attrs.items():
                    facts.setdefault("locals", {})[name] = _local_facts(name, expr)
            elif block.type == "terraform":
                self._read_backend(block, facts)
        if facts:
            result.link["tf"] = facts
        return result

    # -- Blocks ----------------------------------------------------------

    def _emit_resource(
        self, tf_type: str, tf_name: str, block: hcl.Block, path: Path, result: ExtractionResult,
    ) -> None:
        props: dict[str, Any] = {"tf_type": tf_type}
        for attr in ("region", "engine", "instance_class", "instance_type"):
            if (value := hcl.string_value(block.attrs.get(attr, ""))) and "${" not in value:
                props[attr] = value

        cloud_name = _cloud_name(tf_type, block)
        env, source, link = _resource_environment(block, cloud_name, tf_name)
        if cloud_name:
            link["cloud_name"] = cloud_name
        kind = f"tf:{tf_type}"
        result.resources.append(ExtractedResource(
            name=tf_name, kind=kind, environment=env, environment_source=source,
            properties=props, link=link,
            context_snippet=f'resource "{tf_type}" "{tf_name}" in {path.name}',
        ))

        provider = tf_type.split("_", 1)[0]
        result.technologies.append(provider)
        result.edges.append(ExtractedEdge(
            source_name=tf_name, source_kind="resource", source_type=kind,
            target_name=provider, target_kind="technology", rel_type="USES",
        ))
        _emit_references(tf_name, kind, block, result)

    def _emit_data(
        self, tf_type: str, tf_name: str, block: hcl.Block, path: Path, result: ExtractionResult,
    ) -> None:
        kind = f"tf:data:{tf_type}"
        result.resources.append(ExtractedResource(
            name=tf_name, kind=kind,
            context_snippet=f'data "{tf_type}" "{tf_name}" in {path.name}',
        ))
        _emit_references(tf_name, kind, block, result)

    def _emit_module(
        self, name: str, block: hcl.Block, path: Path, result: ExtractionResult,
    ) -> None:
        props: dict[str, Any] = {}
        source = hcl.string_value(block.attrs.get("source", "")) or ""
        if source:
            props["source"] = source
        if version := hcl.string_value(block.attrs.get("version", "")):
            props["version"] = version
        env, env_source, link = _resource_environment(block, name)
        result.resources.append(ExtractedResource(
            name=name, kind="tf:module", environment=env, environment_source=env_source,
            properties=props, link=link, context_snippet=f'module "{name}" in {path.name}',
        ))
        if source:
            result.edges.append(_source_edge(name, "tf:module", source, props.get("version", "")))
        _emit_references(name, "tf:module", block, result)

    def _emit_variable(
        self, name: str, block: hcl.Block, path: Path, facts: dict, result: ExtractionResult,
    ) -> None:
        default = hcl.string_value(block.attrs.get("default", ""))
        if default is None or "${" in default:
            return
        sensitive = block.attrs.get("sensitive", "").strip() == "true"
        value = "<redacted>" if sensitive and default else redact_value(name, default)
        result.entities.append(ExtractedEntity(
            name=name, entity_type="variable", value=value,
            context_snippet=f'variable "{name}" in {path.name}',
        ))
        if value == default and _is_short(default):
            facts.setdefault("vars", {})[name] = default

    def _emit_tfvars(
        self, root: hcl.Block, path: Path, facts: dict, result: ExtractionResult,
    ) -> None:
        values: dict[str, str] = {}
        for name, expr in root.attrs.items():
            raw = hcl.string_value(expr)
            if raw is None:
                continue
            value = redact_value(name, raw)
            result.entities.append(ExtractedEntity(
                name=name, entity_type="variable", value=value,
                context_snippet=f"set in {path.name}",
            ))
            if value == raw and _is_short(raw):
                values[name] = raw
        facts["tfvars"] = values
        # Only these are loaded without -var-file, so only these are certain.
        facts["auto"] = path.name == "terraform.tfvars" or path.name.endswith(".auto.tfvars")

    def _read_backend(self, block: hcl.Block, facts: dict) -> None:
        """Workspace and state names: `prod/terraform.tfstate`, `payments-prod`."""
        for child in block.blocks:
            if child.type not in ("backend", "cloud"):
                continue
            workspaces = child.child("workspaces")
            exprs = [child.attrs.get(k, "") for k in ("key", "prefix", "workspace_key_prefix", "path")]
            if workspaces:
                exprs += [workspaces.attrs.get("name", ""), workspaces.attrs.get("prefix", "")]
            for expr in exprs:
                if env := environment_of(hcl.string_value(expr)):
                    facts.setdefault("env", []).append(env)

    # -- Terragrunt ------------------------------------------------------

    def _emit_terragrunt(self, root: hcl.Block, path: Path, result: ExtractionResult) -> None:
        result.technologies.append("terragrunt")
        terraform = root.child("terraform")
        source = hcl.string_value(terraform.attrs.get("source", "")) if terraform else ""
        if not source and not any(b.type in ("include", "dependency", "unit") for b in root.blocks):
            return  # a shared parent config: it deploys nothing by itself
        name, kind = path.parent.name, "terragrunt:unit"
        env, env_source, link = _resource_environment(
            hcl.Block("", attrs=hcl.object_entries(root.attrs.get("inputs", ""))))
        result.resources.append(ExtractedResource(
            name=name, kind=kind, environment=env, environment_source=env_source, link=link,
            properties={"source": source} if source else {},
            context_snippet=f"Terragrunt unit {name}",
        ))
        if source:
            result.edges.append(_source_edge(name, kind, source, ""))
        paths = [hcl.string_value(b.attrs.get("config_path", ""))
                 for b in root.blocks if b.type == "dependency"]
        for block in root.blocks:
            if block.type == "dependencies":
                paths += re.findall(r'"([^"]+)"', block.attrs.get("paths", ""))
        for target in dict.fromkeys(p for p in paths if p):
            result.edges.append(ExtractedEdge(
                source_name=name, source_kind="resource", source_type=kind,
                target_name=target, target_kind="resource", target_type=kind,
                rel_type="DEPENDS_ON", scope="unit",
            ))


# ---------------------------------------------------------------------------
# References.
# ---------------------------------------------------------------------------

def find_references(expr: str) -> list[tuple[str, str]]:
    """(kind, name) of everything an expression refers to: tf:<type>, tf:data:<type>,
    tf:module and tf:local. Variables, functions and each/count/self are not nodes."""
    out: list[tuple[str, str]] = []
    for m in _REFERENCE_RE.finditer(hcl.code_of(expr)):
        is_data, prefix, name = m.group(1), m.group(2), m.group(3)
        if is_data:
            out.append((f"tf:data:{prefix}", name))
        elif prefix in ("module", "local"):
            out.append((f"tf:{prefix}", name))
        elif "_" in prefix:  # every resource type is <provider>_<thing>
            out.append((f"tf:{prefix}", name))
    return list(dict.fromkeys(out))


def _emit_references(
    name: str, kind: str, block: hcl.Block, result: ExtractionResult,
) -> None:
    """Edges for direct references. A local only stands in for what it refers to, and
    may be declared in another file, so the linker follows those."""
    explicit = find_references(block.attrs.get("depends_on", ""))
    implicit = [r for expr in block.expressions() for r in find_references(expr)]
    for target_kind, target in dict.fromkeys(explicit + implicit):
        if (target_kind, target) == (kind, name):
            continue
        if target_kind == "tf:local":
            result.resources[-1].link.setdefault("locals", []).append(target)
            continue
        result.edges.append(ExtractedEdge(
            source_name=name, source_kind="resource", source_type=kind,
            target_name=target, target_kind="resource", target_type=target_kind,
            rel_type="DEPENDS_ON", scope="dir",
            properties={} if (target_kind, target) in explicit else {"implicit": True},
        ))


def _source_edge(name: str, kind: str, source: str, version: str) -> ExtractedEdge:
    local = source.startswith((".", "/")) or source.startswith("${")
    # git::https://github.com/org/mod.git//sub?ref=v1 -> github.com/org/mod
    remote = re.sub(r"^(?:\w+::)?(?:\w+://)?(?:[^/@]*@)?|(?:\.git)?(?://.*)?(?:\?.*)?$", "", source)
    return ExtractedEdge(
        source_name=name, source_kind="resource", source_type=kind,
        target_name=source if local else remote,
        target_kind="resource" if local else "technology",
        rel_type="USES", scope="srcdir", properties={"version": version} if version else {},
    )


# ---------------------------------------------------------------------------
# Names and environments.
# ---------------------------------------------------------------------------

def _is_short(value: str) -> bool:
    return 0 < len(value) <= 128 and "\n" not in value


def _template(expr: str) -> str:
    """A string or a bare var/local reference as a `${}` template; '' for anything else."""
    expr = expr.strip()
    if _VAR_OR_LOCAL_RE.fullmatch(expr):
        return "${" + expr + "}"
    value = hcl.string_value(expr)
    return value if value and _is_short(value) else ""


def _cloud_name(tf_type: str, block: hcl.Block) -> str:
    """The template for what the provider will call this resource."""
    words = tf_type.split("_")[1:]
    candidates = list(_NAME_ATTRS.get(tf_type, ()))
    if tf_type not in _NAME_ATTRS:
        # aws_eks_node_group: node_group_name; aws_elasticache_cluster: cluster_id.
        # An attribute named after another type (cluster_name) is a reference.
        for i in range(len(words)):
            tail = "_".join(words[i:])
            candidates += [f"{tail}_identifier", f"{tail}_id", f"{tail}_name"]
        candidates.insert(0, "identifier")
    if tf_type not in _NAME_IS_NOT_IDENTITY:
        candidates.append("name")
    for attr in candidates:
        if name := _template(block.attrs.get(attr, "")):
            return name
    if (metadata := block.child("metadata")) and (name := _template(metadata.attrs.get("name", ""))):
        return name  # kubernetes_* resources
    for attr in _TAG_ATTRS[:2]:
        if name := _template(hcl.object_entries(block.attrs.get(attr, "")).get("Name", "")):
            return name
    return ""


def _resource_environment(block: hcl.Block, *names: str) -> tuple[str, str, dict[str, Any]]:
    """(environment, source, link facts) from a block's tags, arguments and names."""
    entries: dict[str, str] = {}
    from_locals: list[str] = []
    metadata = block.child("metadata")
    for owner in (block, metadata):
        for attr in _TAG_ATTRS if owner else ():
            expr = owner.attrs.get(attr, "")
            entries |= hcl.object_entries(expr)
            from_locals += [n for k, n in find_references(expr) if k == "tf:local"]
    for tag in block.blocks:
        if tag.type == "tag":  # aws_autoscaling_group
            key = hcl.string_value(tag.attrs.get("key", ""))
            if key:
                entries.setdefault(key, tag.attrs.get("value", ""))
    entries |= {k: v for k, v in block.attrs.items() if is_env_key(k)}

    tags = {k: _template(v) for k, v in entries.items() if is_env_key(k)}
    literal = {k: v for k, v in tags.items() if v and "${" not in v}
    tagged = environment_from_tags(literal)
    link: dict[str, Any] = {}
    if tagged[1] != "tag":
        if templates := [v for v in tags.values() if "${" in v]:
            link["env"] = templates
        if from_locals:
            link["env_locals"] = from_locals
    namespace = _template((metadata or block).attrs.get("namespace", ""))
    env, source = best_environment(
        tagged, environment_from_name(namespace, "namespace"), *map(environment_from_name, names))
    return env, source, link


def _add_dir_environment(facts: dict, expr: str) -> None:
    for key, value in hcl.object_entries(expr).items():
        if is_env_key(key) and (template := _template(value)):
            facts.setdefault("env", []).append(environment_of(template) or template)
    for kind, name in find_references(expr):
        if kind == "tf:local":
            facts.setdefault("env_locals", []).append(name)


def _local_facts(name: str, expr: str) -> dict[str, Any]:
    facts: dict[str, Any] = {}
    if refs := find_references(expr):
        facts["refs"] = refs
    value = _template(expr)
    if value and redact_value(name, value) == value:
        facts["value"] = value
    env = [t for k, v in hcl.object_entries(expr).items() if is_env_key(k) and (t := _template(v))]
    if env:
        facts["env"] = env
    return facts
