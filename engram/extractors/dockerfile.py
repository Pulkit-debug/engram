"""Dockerfile extractor.

Emits:
  * one ExtractedResource of kind "docker:image" per Dockerfile
  * ExtractedEntity rows for env_var defs, env_ref usages, build args, exposed ports.
  * Edges: the image DEPENDS_ON each external base image. A stage that builds on
    an earlier stage (`FROM build AS test`) is not a dependency.

Snippets name the instruction, never its arguments: `ENV TOKEN abc` and
`RUN curl -H "Authorization: ..."` would put credentials in the graph.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

from engram.extractors.base import (
    BaseExtractor,
    ExtractedEdge,
    ExtractedEntity,
    ExtractedResource,
    ExtractionResult,
    environment_from_name,
    environment_from_tags,
    image_name,
)


_INSTRUCTION_RE = re.compile(
    r"^(FROM|EXPOSE|ENV|ARG|COPY|ADD|RUN|CMD|ENTRYPOINT|WORKDIR|LABEL|VOLUME|USER|HEALTHCHECK)\s+(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_VAR_RE = re.compile(r"(?<![\\$])\$(?:\{([A-Za-z_]\w*)(?::?-([^}]*))?[^}]*\}|([A-Za-z_]\w*))")
_HEREDOC_RE = re.compile(r"<<-?([\"']?)([A-Za-z_]\w*)\1")
# Always set by the shell or by BuildKit, so not something the image needs from outside.
_AMBIENT = frozenset({
    "PATH", "HOME", "PWD", "OLDPWD", "USER", "SHELL", "HOSTNAME", "RANDOM", "IFS", "BASH_SOURCE",
    "TARGETPLATFORM", "TARGETARCH", "TARGETOS", "TARGETVARIANT", "BUILDPLATFORM", "BUILDARCH",
    "BUILDOS", "BUILDVARIANT",
})


class DockerfileExtractor(BaseExtractor):
    def extract(self, path: Path, content: str) -> ExtractionResult:
        result = ExtractionResult(file_path=str(path))
        result.technologies.append("docker")

        stages: dict[str, str] = {}             # name -> the image it is built on
        base_images: list[str] = []
        final_base = ""
        known = dict.fromkeys(_AMBIENT, "")     # ENV and ARG values seen so far
        labels: dict[str, str] = {}
        referenced: set[str] = set()

        for instr, args in _instructions(content):
            if instr == "FROM":
                parts = [p for p in args.split() if not p.startswith("--")]
                if not parts:
                    continue
                image = _expand(parts[0], known)
                if image.lower() not in stages:
                    base_images.append(image)
                final_base = stages.get(image.lower(), image)
                if len(parts) >= 3 and parts[1].upper() == "AS":
                    stages[parts[2].lower()] = final_base
            elif instr in ("COPY", "ADD") and (m := re.search(r"--from=(\S+)", args)):
                source = _expand(m[1], known)
                if not source.isdigit() and source.lower() not in stages:
                    base_images.append(source)
            elif instr == "EXPOSE":
                for port in _expand(args, known).split():
                    if not port[0].isdigit():
                        continue
                    result.entities.append(ExtractedEntity(
                        name=port.split("/")[0], entity_type="port", value=port,
                        context_snippet=f"EXPOSE {port}"))
            elif instr == "LABEL":
                labels |= dict(_split_env_pairs(args))
            elif instr == "ARG":
                for key, value in _split_env_pairs(args) if "=" in args else [(args.split()[0], "")]:
                    if key not in known:
                        result.entities.append(ExtractedEntity(
                            name=key, entity_type="build_arg", value=value,
                            context_snippet=f"ARG {key}"))
                    known[key] = value or known.get(key, "")

            pairs = _split_env_pairs(args) if instr == "ENV" else []
            known |= {k: known.get(k, "") for k, _value in pairs}
            for name, _default, bare in _VAR_RE.findall(args):
                name = name or bare
                if name.isupper() and name not in known and name not in referenced:
                    referenced.add(name)
                    result.entities.append(ExtractedEntity(
                        name=name, entity_type="env_ref",
                        context_snippet=f"used by {instr} in {path.name}"))

            for key, value in pairs:
                known[key] = _expand(value, known)
                result.entities.append(ExtractedEntity(
                    name=key, entity_type="env_var", value=known[key],
                    context_snippet=f"ENV {key}"))

        # The Dockerfile itself is one image resource, named after its directory.
        stem = path.name.lower()
        resource_name = path.stem if stem.endswith((".dockerfile", ".containerfile")) else path.parent.name
        env, source = environment_from_tags(labels)
        if not env:
            env, source = environment_from_name(resource_name)
        result.resources.append(ExtractedResource(
            name=resource_name, kind="docker:image", environment=env, environment_source=source,
            properties={
                "base_images": base_images,
                "stages": list(stages),
                "final_base": final_base,
            },
            context_snippet=f"Dockerfile {path.name}",
        ))

        for image in dict.fromkeys(base_images):
            tech = image_name(image)
            if tech:
                result.technologies.append(tech)
                result.edges.append(ExtractedEdge(
                    source_name=resource_name, source_kind="resource", source_type="docker:image",
                    target_name=tech, target_kind="technology", rel_type="DEPENDS_ON",
                    properties={"image_ref": image},
                ))
        return result


def _instructions(content: str) -> list[tuple[str, str]]:
    """(INSTRUCTION, arguments), with continuations joined and heredoc bodies skipped."""
    lines = content.splitlines()
    escape = "`" if re.match(r"(?i)\s*#\s*escape\s*=\s*`", content) else "\\"
    out: list[tuple[str, str]] = []
    i = 0
    while i < len(lines):
        parts: list[str] = []
        while i < len(lines):
            line = lines[i].strip()
            i += 1
            # Comments and blank lines inside a continuation are dropped by Docker.
            if line.startswith("#") or (not line and parts):
                continue
            if line.endswith(escape):
                parts.append(line[:-1])
                continue
            parts.append(line)
            break
        m = _INSTRUCTION_RE.match(" ".join(parts).strip())
        if not m:
            continue
        instr, args = m[1].upper(), m[2].strip()
        out.append((instr, args))
        if instr in ("RUN", "COPY", "ADD"):
            for _quote, tag in _HEREDOC_RE.findall(args):
                end = next((j for j in range(i, len(lines)) if lines[j].strip() == tag), None)
                if end is not None:
                    i = end + 1
    return out


def _expand(text: str, known: dict[str, str]) -> str:
    """Fill in variables whose value the Dockerfile itself gives."""
    def value(m: re.Match[str]) -> str:
        return known.get(m[1] or m[3]) or m[2] or m[0]
    return _VAR_RE.sub(value, text)


def _split_env_pairs(args: str) -> list[tuple[str, str]]:
    """Parse the right-hand side of an ENV instruction into (key, value) pairs.

    Dockerfile supports two ENV syntaxes:
      ENV K=v K2=v2          (multiple pairs on one line)
      ENV K   value with spaces  (single pair, value continues to end of line)
    """
    parts = args.strip().split(None, 1)
    if not parts:
        return []
    if "=" not in parts[0]:
        return [(parts[0], parts[1] if len(parts) > 1 else "")]
    lexer = shlex.shlex(args, posix=True, punctuation_chars=False)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:  # unbalanced quote
        tokens = args.split()
    return [(k, v) for k, sep, v in (t.partition("=") for t in tokens) if sep and k]
