"""Smaller DevOps extractors: Jenkinsfile, Makefile, shell, .env.

All deterministic, regex/line-based: the structure is simple enough that
handwritten parsers are correct and need no grammar.
"""

from __future__ import annotations

import re
from pathlib import Path

from engram.extractors.base import (
    BaseExtractor,
    ExtractedEdge,
    ExtractedEntity,
    ExtractedResource,
    ExtractionResult,
    environment_from_name,
    image_edge,
)


# ---------------------------------------------------------------------------
# Jenkinsfile
# ---------------------------------------------------------------------------

_STAGE_RE = re.compile(r'\bstage\s*\(\s*(?:name\s*:\s*)?(["\'])(.+?)\1\s*\)\s*\{')
_AGENT_IMAGE_RE = re.compile(
    r'\bdocker\s*\{[^{}]*?\bimage\s+["\']([^"\']+)["\']'
    r'|\bdocker\s+["\']([^"\']+)["\']'
    r'|\bdocker\.image\s*\(\s*["\']([^"\']+)["\']')
_ENV_BLOCK_RE = re.compile(r"\benvironment\s*\{")
# Either   KEY = 'quoted value'   or   KEY = bareword
# (the bareword form is what Jenkins uses for `credentials('x')` calls).
_ENV_PAIR_RE = re.compile(
    r"^\s*([A-Za-z_]\w*)\s*=\s*"
    r"(?:'([^'\n]*)'"
    r'|"([^"\n]*)"'
    r"|([^\n;}]+))",
    re.MULTILINE,
)
_GROOVY_ENV_RE = re.compile(r"\benv\.([A-Za-z_]\w*)(?!\s*=[^=])\b")
_GROOVY_TOKEN_RE = re.compile(
    r"'''.*?'''|\"\"\".*?\"\"\"|'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\"|//[^\n]*|/\*.*?\*/",
    re.DOTALL)


class JenkinsfileExtractor(BaseExtractor):
    def extract(self, path: Path, content: str) -> ExtractionResult:
        result = ExtractionResult(file_path=str(path))
        result.technologies.append("jenkins")
        # Drop comments, but not the // in 'https://...'.
        content = _GROOVY_TOKEN_RE.sub(
            lambda m: "" if m[0].startswith(("//", "/*")) else m[0], content)

        # Pipeline resource itself.
        pipeline_name = path.parent.name if path.name.lower().startswith("jenkinsfile") else path.stem
        pipeline = "jenkins:pipeline"
        result.resources.append(ExtractedResource(
            name=pipeline_name, kind=pipeline,
            context_snippet=f"Jenkins pipeline {path.name}",
        ))

        # Stages.
        for name in dict.fromkeys(m[2] for m in _STAGE_RE.finditer(content)):
            env, source = environment_from_name(name)
            result.resources.append(ExtractedResource(
                name=name, kind="jenkins:stage", environment=env, environment_source=source,
                context_snippet=f"stage('{name}') in {path.name}",
            ))
            result.edges.append(ExtractedEdge(
                source_name=name, source_kind="resource", source_type="jenkins:stage",
                target_name=pipeline_name, target_kind="resource", target_type=pipeline,
                rel_type="BELONGS_TO",
            ))

        # Docker agent images.
        for m in _AGENT_IMAGE_RE.finditer(content):
            if e := image_edge(pipeline_name, pipeline, m[1] or m[2] or m[3]):
                result.technologies.append(e.target_name)
                result.edges.append(e)

        # Environment blocks.
        defined: set[str] = set()
        for m in _ENV_BLOCK_RE.finditer(content):
            for kv in _ENV_PAIR_RE.finditer(_braced(content, m.end())):
                defined.add(kv[1])
                result.entities.append(ExtractedEntity(
                    name=kv[1], entity_type="env_var",
                    value=(kv[2] or kv[3] or kv[4] or "").strip(),
                    context_snippet=f"environment block in {path.name}",
                ))
        for name in dict.fromkeys(_GROOVY_ENV_RE.findall(content)):
            if name not in defined:
                result.entities.append(ExtractedEntity(
                    name=name, entity_type="env_ref",
                    context_snippet=f"env.{name} in {path.name}",
                ))
        return result


def _braced(text: str, start: int) -> str:
    """Body of the block whose `{` is just before start, `${}` in strings included."""
    depth, i = 1, start
    while i < len(text):
        if text[i] in "'\"" and (m := _GROOVY_TOKEN_RE.match(text, i)):
            i = m.end()
            continue
        depth += (text[i] == "{") - (text[i] == "}")
        if depth == 0:
            return text[start:i]
        i += 1
    return text[start:]


# ---------------------------------------------------------------------------
# Makefile
# ---------------------------------------------------------------------------

_TARGET_RE = re.compile(r"^([A-Za-z_][\w./ \t-]*?)\s*::?(?!=)", re.MULTILINE)
_MAKE_VAR_RE = re.compile(
    r"^(?:export[ \t]+|override[ \t]+)*([A-Za-z_]\w*)[ \t]*(?::{0,3}|\?|\+)=[ \t]*(.*)$", re.MULTILINE)


class MakefileExtractor(BaseExtractor):
    def extract(self, path: Path, content: str) -> ExtractionResult:
        result = ExtractionResult(file_path=str(path))
        result.technologies.append("make")
        content = content.replace("\\\n", " ")

        result.resources.append(ExtractedResource(
            name=path.parent.name, kind="make:file",
            context_snippet=f"Makefile {path.name}",
        ))

        variables = list(_MAKE_VAR_RE.finditer(content))
        assigned = {m.start() for m in variables}
        targets: dict[str, None] = {}
        for m in _TARGET_RE.finditer(content):
            if m.start() not in assigned:
                targets |= dict.fromkeys(m[1].split())
        for target in targets:
            if target.startswith(".") or "%" in target:
                continue
            env, source = environment_from_name(target)
            result.resources.append(ExtractedResource(
                name=target, kind="make:target", environment=env, environment_source=source,
                context_snippet=f"target '{target}' in {path.name}",
            ))

        for m in variables:
            result.entities.append(ExtractedEntity(
                name=m[1], entity_type="make_var",
                value=m[2].split(" #")[0].strip(),
                context_snippet=f"Makefile var in {path.name}",
            ))

        return result


# ---------------------------------------------------------------------------
# Shell scripts
# ---------------------------------------------------------------------------

_SOURCE_RE = re.compile(r"^\s*(?:source|\.)\s+(\"[^\"\n]+\"|'[^'\n]+'|[^\s#;&|]+)", re.MULTILINE)
# "$(dirname "$0")" and "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)": the script's directory.
_SCRIPT_DIR_RE = re.compile(r"\$\(dirname\s+(?:--\s+)?(\"?)\$(?:0|\{?(?:BASH_SOURCE|0)[^\"\s)]*)\1\)")
_CD_PWD_RE = re.compile(r"\$\(cd\s+(?:--\s+)?\"?\.\"?(?:\s*[&>][^)]*?)?\s*&&\s*pwd(?:\s+-P)?\)")
_EXPORT_RE = re.compile(r"^\s*(?:export|declare\s+-x)\s+(.+)$", re.MULTILINE)
_ASSIGN_RE = re.compile(
    r"([A-Za-z_]\w*)(?:=(\"(?:\\.|[^\"\\])*\"|'[^']*'|\$\([^)\n]*\)|[^\s;&|]*))?(?=[\s;&|]|$)")
_LOCAL_ASSIGN_RE = re.compile(
    r"(?:^|[;&|(]|\bdo\b|\bthen\b)\s*(?:local\s+|readonly\s+|declare\s+(?:-\w+\s+)*)?([A-Z_][A-Z0-9_]*)=(\S*)"
    r"|\bfor\s+([A-Z_][A-Z0-9_]*)\s+in\b"
    r"|\bread\s+(?:-\w+\s+)*([A-Z_][A-Z0-9_]*)", re.MULTILINE)
_VAR_REF_RE = re.compile(r"(?<!\\)\$(?:\{[#!]?([A-Z_][A-Z0-9_]*)|([A-Z_][A-Z0-9_]*))")
_SHELL_BUILTINS = frozenset({
    "BASH_SOURCE", "BASH_VERSION", "BASH_REMATCH", "FUNCNAME", "LINENO", "RANDOM", "SECONDS",
    "OLDPWD", "PWD", "IFS", "OPTARG", "OPTIND", "PIPESTATUS", "REPLY", "UID", "EUID", "PPID",
    "HOME", "PATH", "USER", "SHELL", "HOSTNAME", "_",
})


class ShellExtractor(BaseExtractor):
    def extract(self, path: Path, content: str) -> ExtractionResult:
        result = ExtractionResult(file_path=str(path))
        result.technologies.append("shell")
        code = re.sub(r"(?m)(?:^|(?<=\s))#.*$", "", content.replace("\\\n", " "))
        code = _CD_PWD_RE.sub(".", _SCRIPT_DIR_RE.sub(".", code))

        # The script as a resource.
        env, source = environment_from_name(path.stem)
        result.resources.append(ExtractedResource(
            name=path.stem, kind="shell:script", environment=env, environment_source=source,
            context_snippet=f"shell script {path.name}",
        ))

        # Exports.
        local: set[str] = set(_SHELL_BUILTINS)
        for m in _EXPORT_RE.finditer(code):
            for name, value in _ASSIGN_RE.findall(m[1]):
                if not name:
                    continue
                if f"{name}=" not in m[1]:
                    if name not in local and name.isupper():
                        result.entities.append(ExtractedEntity(
                            name=name, entity_type="env_var",
                            context_snippet=f"exported in {path.name}"))
                    continue
                # `export X=${X:-default}` still reads X from outside.
                if not re.search(rf"\$\{{?{name}\b", value):
                    local.add(name)
                result.entities.append(ExtractedEntity(
                    name=name, entity_type="env_var", value=value.strip("\"'"),
                    context_snippet=f"exported in {path.name}",
                ))

        # What the script sets for itself is not an input from the environment.
        for name, value, loop, read in _LOCAL_ASSIGN_RE.findall(code):
            name = name or loop or read
            if not re.search(rf"\$\{{?{name}\b", value):
                local.add(name)
        for name in dict.fromkeys(a or b for a, b in _VAR_REF_RE.findall(code)):
            if name not in local:
                result.entities.append(ExtractedEntity(
                    name=name, entity_type="env_ref",
                    context_snippet=f"referenced in {path.name}",
                ))

        # Sourced files.
        for m in _SOURCE_RE.finditer(code):
            # By convention ${SCRIPT_DIR} is where the script is.
            target = re.sub(r"^\$\{?\w*(?:DIR|dir)\w*\}?/", "./", m[1].strip("\"'"))
            if "$" not in target:
                result.edges.append(ExtractedEdge(
                    source_name=path.stem, source_kind="resource", source_type="shell:script",
                    target_name=target, target_kind="file", rel_type="SOURCES", scope="path",
                ))

        return result


# ---------------------------------------------------------------------------
# .env files
# ---------------------------------------------------------------------------

_ENV_PAIR_LINE_RE = re.compile(
    r"^[ \t]*(?:export[ \t]+)?([A-Za-z_][\w.-]*)[ \t]*=[ \t]*"
    r"(?:\"((?:\\.|[^\"\\])*)\"|'([^']*)'|`([^`]*)`|([^\n]*))",
    re.MULTILINE)


class EnvFileExtractor(BaseExtractor):
    def extract(self, path: Path, content: str) -> ExtractionResult:
        result = ExtractionResult(file_path=str(path))

        for m in _ENV_PAIR_LINE_RE.finditer(content):
            quoted = next((g for g in m.groups()[1:4] if g is not None), None)
            # In an unquoted value, " #" starts a comment.
            value = quoted if quoted is not None else re.split(r"(?:^|\s)#", m[5])[0].strip()
            result.entities.append(ExtractedEntity(
                name=m[1], entity_type="env_var", value=value,
                context_snippet=f"defined in {path.name}",
            ))

        # The env file itself as a resource (so it appears in service maps).
        result.resources.append(ExtractedResource(
            name=path.name, kind="env:file",
            context_snippet=f"env file {path.name}",
        ))
        return result
