"""Extractor interface and shared data structures.

Two output kinds:
  * ExtractedResource — an infra structural unit (k8s Deployment, tf resource,
    docker-compose service, helm chart). Has a kind, name, environment, and
    arbitrary properties.
  * ExtractedEntity   — a code-level unit (function, class, env_var, package).
    Kept distinct so that risk-tier/blast-radius logic only walks Resources.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from engram.safety.blast_radius import infer_environment_from_path


@dataclass
class ExtractedResource:
    """A structural unit of infrastructure."""

    name: str
    kind: str                                # e.g. "k8s:Deployment", "tf:aws_rds_instance"
    namespace: str = ""
    environment: str = ""                    # what the resource itself says; '' = nothing
    properties: dict[str, Any] = field(default_factory=dict)
    context_snippet: str = ""
    # Which signal `environment` came from: tag | namespace | name | weak | label.
    environment_source: str = ""
    # Facts only the linker can finish, because the answer is in another file.
    link: dict[str, Any] = field(default_factory=dict)


@dataclass
class ExtractedEntity:
    """A code-level entity (function, env_var, import, etc.)."""

    name: str
    entity_type: str                         # function, class, env_var, env_ref, package, ...
    value: str = ""
    context_snippet: str = ""
    owner: str = ""                          # keeps two containers' DATABASE_URL apart


@dataclass
class ExtractedEdge:
    """An extractor-declared relationship. Endpoints are given by NAME; the
    linker (engram/linker.py) turns them into UIDs once every file is known."""

    source_name: str
    source_kind: str                         # 'resource' | 'entity' | 'file'
    target_name: str
    target_kind: str                         # 'resource' | 'entity' | 'technology' | 'service'
    rel_type: str                            # DEPENDS_ON | USES | MOUNTS | EXPOSES_PORT | CONFIGURES | ...
    properties: dict[str, Any] = field(default_factory=dict)
    # A Deployment and a Service are both called "payments"; the kind tells them apart.
    source_type: str = ""
    source_namespace: str = ""
    target_type: str = ""                    # resource kind, or entity_type for entities
    target_namespace: str = ""
    # Where to look for the target: file | dir | srcdir | unit | path | compose | k8s | host | chart
    scope: str = "file"
    # Technology to link when the target is not in the repo (e.g. a registry chart).
    fallback: str = ""


@dataclass
class ExtractionResult:
    """Full output of one extractor on one file."""

    file_path: str
    resources: list[ExtractedResource] = field(default_factory=list)
    entities: list[ExtractedEntity] = field(default_factory=list)
    edges: list[ExtractedEdge] = field(default_factory=list)
    technologies: list[str] = field(default_factory=list)
    # Optional embeddable text content for files with no obvious linear body.
    text_content: str | None = None
    # Environment hint for the FILE itself (e.g. path contains '/prod/').
    environment_hint: str = ""
    # Whole-file facts for the linker (Terraform locals, kustomize includes, ...).
    link: dict[str, Any] = field(default_factory=dict)


class BaseExtractor(ABC):
    """Interface every file-type extractor implements."""

    @abstractmethod
    def extract(self, path: Path, content: str) -> ExtractionResult:
        """Extract resources, entities, edges, technologies from one file."""
        ...

    def accepts(self, content: str) -> bool:
        """False for a file that only shares an extension with this format."""
        return True


# ---------------------------------------------------------------------------
# Environment signals.
# ---------------------------------------------------------------------------

_ENV_KEY_RE = re.compile(r"(?:^|[./_-])(?:env|environment|stage|tier|env_?name)$", re.IGNORECASE)
# `tier: backend` and `stage: build` are not environments, so these keys only
# count when the value is one we recognise.
_AMBIGUOUS_KEY_RE = re.compile(r"(?:^|[./_-])(?:stage|tier)$", re.IGNORECASE)
_WEAK_WORDS = frozenset({"test", "testing", "local"})
_DEV_WORDS = frozenset({"dev", "develop", "development", "sandbox", "nonprod", "non", "no", "not"})


def is_env_key(key: str) -> bool:
    return bool(_ENV_KEY_RE.search(key))


def environment_of(value: Any) -> str:
    """Canonical environment named by a tag, variable or namespace; '' if none."""
    return infer_environment_from_path(value) if isinstance(value, str) else ""


def environment_from_tags(tags: Any) -> tuple[str, str]:
    """(environment, source) from a tag/label map. An unrecognised value such as
    `environment: demo` is reported with source 'label' so it never outranks a
    directory called prod."""
    if not isinstance(tags, dict):
        return "", ""
    unknown = ""
    keys = [k for k in tags if isinstance(k, str) and is_env_key(k) and isinstance(tags[k], str)]
    for key in sorted(keys, key=lambda k: bool(_AMBIGUOUS_KEY_RE.search(k))):
        value = tags[key]
        if env := environment_of(value):
            return env, "tag"
        if not _AMBIGUOUS_KEY_RE.search(key) and re.fullmatch(r"[\w.-]{1,40}", value):
            unknown = unknown or value.lower()
    return (unknown, "label") if unknown else ("", "")


def environment_from_name(name: str, source: str = "name") -> tuple[str, str]:
    """(environment, source) from a name such as payments-prod. "test" or "local"
    inside a name is too weak to turn a prod directory green."""
    name = re.sub(r"\$\{[^}]*\}", "", name)
    env = environment_of(name)
    if env == "dev" and not (source == "namespace" and name.lower() in _WEAK_WORDS):
        words = {w.rstrip("0123456789") for w in re.split(r"[^a-z0-9]+", name.lower())}
        if words & _WEAK_WORDS and not words & _DEV_WORDS:
            return env, "weak"
    return (env, source) if env else ("", "")


# Strongest first. The linker slots the directory in between "dir" and "weak".
ENV_RANK = {s: i for i, s in enumerate(
    ("tag", "namespace", "name", "dir", "path", "weak", "used_by", "label"))}


def best_environment(*signals: tuple[str, str]) -> tuple[str, str]:
    """The strongest (environment, source) signal."""
    return min((s for s in signals if s[0]), key=lambda s: ENV_RANK[s[1]], default=("", ""))


# ---------------------------------------------------------------------------
# YAML. One loader for every YAML-based extractor.
# ---------------------------------------------------------------------------

YAML_ERRORS = (yaml.YAMLError, ValueError, TypeError, RecursionError, OverflowError)


class TolerantLoader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):  # type: ignore[misc]
    """SafeLoader that reads DevOps YAML the way its tools do.

    Unknown tags (!reference, !vault, !reset) keep their value instead of losing
    the file, and YAML 1.1 surprises are off: `on:` is not True, `22:22` is not
    1342, and dates stay strings.
    """


def _build_resolvers() -> dict[str, list[tuple[str, re.Pattern[str]]]]:
    out: dict[str, list[tuple[str, re.Pattern[str]]]] = {}
    for tag, pattern, first in (
        ("bool", r"^(?:true|True|TRUE|false|False|FALSE)$", "tTfF"),
        ("int", r"^[-+]?(?:0|[1-9][0-9]*|0[0-7]+|0x[0-9a-fA-F]+)$", "-+0123456789"),
        ("float", r"^[-+]?(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][-+][0-9]+)?$", "-+0123456789."),
        ("null", r"^(?:~|null|Null|NULL|)$", ["~", "n", "N", ""]),
        ("merge", r"^(?:<<)$", "<"),
    ):
        for ch in first:
            out.setdefault(ch, []).append((f"tag:yaml.org,2002:{tag}", re.compile(pattern)))
    return out


def _construct_unknown(loader: Any, _suffix: Any, node: Any) -> Any:
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_mapping(node, deep=True)


TolerantLoader.yaml_implicit_resolvers = _build_resolvers()
TolerantLoader.add_multi_constructor("!", _construct_unknown)
TolerantLoader.add_multi_constructor("tag:", _construct_unknown)


def load_yaml_documents(content: str, loader: Any = TolerantLoader) -> list[Any]:
    """Every readable document. One broken document does not lose the others."""
    try:
        return list(yaml.load_all(content, Loader=loader))
    except YAML_ERRORS:
        pass
    docs: list[Any] = []
    for chunk in re.split(r"(?m)^---(?=\s|$)", content):
        try:
            docs.extend(yaml.load_all(chunk, Loader=loader))
        except YAML_ERRORS:
            continue
    return docs


def load_rendered_documents(content: str) -> list[Any]:
    """Documents of a template we rendered ourselves. We cannot fill in every
    expression, so leave out the lines that make a document unreadable."""
    docs: list[Any] = []
    for chunk in re.split(r"(?m)^---(?=\s|$)", content):
        lines = chunk.split("\n")
        for _attempt in range(12):
            try:
                docs.extend(yaml.load_all("\n".join(lines), Loader=TolerantLoader))
                break
            except yaml.MarkedYAMLError as exc:
                # The context is where the parser started to go wrong, if it knows.
                mark = exc.context_mark if "simple key" in str(exc.context) else exc.problem_mark
                if mark is None or mark.line >= len(lines) or not lines[mark.line].strip():
                    break
                lines[mark.line] = ""
            except YAML_ERRORS:
                break
    return docs


def as_dict(value: Any) -> dict[Any, Any]:
    return value if isinstance(value, dict) else {}


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


# ---------------------------------------------------------------------------
# Shared parsing helpers.
# ---------------------------------------------------------------------------

_DEFAULTED_VAR_RE = re.compile(r"\$\{\w+:?-([^{}]*)\}")


def image_name(ref: str) -> str:
    """The technology behind an image reference: localhost:5000/x/postgres:15 -> postgres."""
    ref = _DEFAULTED_VAR_RE.sub(r"\1", ref.strip().strip("\"'"))
    name = ref.split("@", 1)[0].rsplit("/", 1)[-1].split(":", 1)[0].lower()
    return name if re.fullmatch(r"[a-z0-9][a-z0-9._-]*", name) and name != "scratch" else ""


def image_edge(source_name: str, source_type: str, ref: str, rel_type: str = "USES",
               namespace: str = "") -> ExtractedEdge | None:
    tech = image_name(ref)
    if not tech:
        return None
    return ExtractedEdge(
        source_name=source_name, source_kind="resource", source_type=source_type,
        source_namespace=namespace, target_name=tech, target_kind="technology",
        rel_type=rel_type, properties={"image_ref": ref},
    )


# ---------------------------------------------------------------------------
# Registry. Lazy imports so missing optional deps don't break the whole module.
# ---------------------------------------------------------------------------

_CACHE: dict[str, BaseExtractor] = {}

_NOT_A_VARIANT = frozenset({
    ".py", ".go", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs", ".rb", ".rs", ".java", ".sh",
    ".bash", ".zsh", ".md", ".rst", ".txt", ".html", ".json", ".yaml", ".yml", ".toml",
    ".tf", ".hcl", ".lock", ".bak", ".swp", ".orig", ".j2", ".tmpl", ".tpl", ".dockerignore",
})


def _make(cls: type[BaseExtractor]) -> BaseExtractor:
    key = cls.__name__
    if key not in _CACHE:
        _CACHE[key] = cls()
    return _CACHE[key]


def get_extractor(path: Path) -> BaseExtractor | None:
    """Pick the right extractor for a file. Returns None if no match."""
    from engram.extractors.compose_ext import DockerComposeExtractor
    from engram.extractors.devops_ext import (
        EnvFileExtractor, JenkinsfileExtractor, MakefileExtractor, ShellExtractor,
    )
    from engram.extractors.dockerfile import DockerfileExtractor
    from engram.extractors.helm_ext import HelmChartExtractor, HelmValuesExtractor
    from engram.extractors.js_ts_ext import JsTsExtractor
    from engram.extractors.python_ext import PythonExtractor
    from engram.extractors.terraform_ext import TerraformExtractor
    from engram.extractors.yaml_ext import JsonExtractor, YAMLExtractor

    name = path.name.lower()
    ext = path.suffix.lower()

    # Exact-name infra files.
    NAME_MAP: dict[str, type[BaseExtractor]] = {
        "chart.yaml": HelmChartExtractor,
        "chart.yml": HelmChartExtractor,
        "values.yaml": HelmValuesExtractor,
        "values.yml": HelmValuesExtractor,
        "gnumakefile": MakefileExtractor,
        "kustomization": YAMLExtractor,
        ".envrc": EnvFileExtractor,
        ".env": EnvFileExtractor,
    }
    if name in NAME_MAP:
        return _make(NAME_MAP[name])

    is_yaml = ext in (".yaml", ".yml")
    if is_yaml:
        # Helm values variants like values-prod.yaml, values.staging.yml.
        if name.startswith(("values.", "values-", "values_")):
            return _make(HelmValuesExtractor)
        if re.match(r"(?:docker-)?compose(?:[._-].*)?\.ya?ml$", name):
            return _make(DockerComposeExtractor)

    # Variants: Dockerfile.prod, Jenkinsfile.release, .env.production. The suffix
    # must not be another language's: compose_utils.py is Python, Dockerfile.md is prose.
    if ext not in _NOT_A_VARIANT:
        for prefix, cls in (
            ("dockerfile", DockerfileExtractor),
            ("containerfile", DockerfileExtractor),
            ("jenkinsfile", JenkinsfileExtractor),
            ("makefile", MakefileExtractor),
            (".env", EnvFileExtractor),
        ):
            if name == prefix or (name.startswith(prefix) and name[len(prefix)] in ".-_"):
                return _make(cls)

    # Extension match.
    EXT_MAP: dict[str, type[BaseExtractor]] = {
        ".py": PythonExtractor,
        ".tf": TerraformExtractor,
        ".tfvars": TerraformExtractor,
        ".hcl": TerraformExtractor,
        ".yaml": YAMLExtractor,
        ".yml": YAMLExtractor,
        ".json": JsonExtractor,
        ".template": JsonExtractor,
        ".dockerfile": DockerfileExtractor,
        ".jenkinsfile": JenkinsfileExtractor,
        ".mk": MakefileExtractor,
        ".env": EnvFileExtractor,
        ".js": JsTsExtractor,
        ".jsx": JsTsExtractor,
        ".ts": JsTsExtractor,
        ".tsx": JsTsExtractor,
        ".mjs": JsTsExtractor,
        ".cjs": JsTsExtractor,
        ".mts": JsTsExtractor,
        ".cts": JsTsExtractor,
        ".sh": ShellExtractor,
        ".bash": ShellExtractor,
        ".zsh": ShellExtractor,
    }
    if ext in EXT_MAP:
        return _make(EXT_MAP[ext])

    return None
