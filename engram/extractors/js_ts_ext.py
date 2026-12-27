"""JavaScript / TypeScript extractor.

A comment- and string-aware regex pass over the four things Engram stores:
imports, functions, classes and environment variables. It deliberately uses no
tree-sitter grammar: current tree-sitter-language-pack releases download
grammars from GitHub on first use, and indexing must work offline.
"""

from __future__ import annotations

import re
from pathlib import Path

from engram.extractors.base import (
    BaseExtractor,
    ExtractedEntity,
    ExtractionResult,
)


_NAME = r"[A-Za-z_$][\w$]*"
_IMPORT_RE = re.compile(
    r"""^\s*(?:import|export)\s+(?:type\s+)?(?:[\w*{}$,\s]+?\s*from\s*)?["']([^"'\n]+)["']""",
    re.MULTILINE,
)
_REQUIRE_RE = re.compile(r"""\b(?:require|import)\s*\(\s*["']([^"'\n]+)["']\s*\)""")
_FUNCTION_RE = re.compile(rf"\bfunction\s*\*?\s*({_NAME})\s*[(<]")
_ARROW_NAME_RE = re.compile(
    rf"\b(?:const|let|var)\s+({_NAME})\s*(?::[^=\n]+)?=\s*(?:async\s*)?"
    rf"(?:function\b|(?:\([^()]*(?:\([^()]*\)[^()]*)*\)|{_NAME})\s*(?::[^=\n]+)?=>)")
_CLASS_RE = re.compile(rf"\bclass\s+({_NAME})\s*(?:<[^{{]*>)?\s*(?:extends\b|implements\b|\{{)")

_ENV_OBJECT = r"(?:process\.env|import\.meta\.env|Bun\.env)"
_ENV_RE = re.compile(
    rf"""{_ENV_OBJECT}(?:\??\.([A-Za-z_]\w*)|(?:\?\.)?\[\s*["'`]([A-Za-z_]\w*)["'`]\s*\])"""
    r"""|\bDeno\.env\.get\(\s*["']([A-Za-z_]\w*)["']""")
_ENV_WRITE_RE = re.compile(r"\s*=[^=>]")
_DESTRUCTURE_RE = re.compile(rf"\{{([^{{}}]*)\}}\s*=\s*{_ENV_OBJECT}\b(?!\s*[.\[])")
# Vite and Node built-ins under import.meta.env that nobody sets.
_VITE_BUILTINS = frozenset({"MODE", "BASE_URL", "PROD", "DEV", "SSR"})

# Strings and templates first, so that // inside 'https://x' is not a comment.
_TOKEN_RE = re.compile(
    r"\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`|/\*.*?\*/|//[^\n]*", re.DOTALL)


class JsTsExtractor(BaseExtractor):
    def extract(self, path: Path, content: str) -> ExtractionResult:
        result = ExtractionResult(file_path=str(path))
        typescript = path.suffix.lower() in (".ts", ".tsx", ".mts", ".cts")
        result.technologies.append("typescript" if typescript else "javascript")

        code = _TOKEN_RE.sub(lambda m: "" if m[0][:2] in ("//", "/*") else m[0], content)
        # Names in declarations must not come from inside a string.
        bare = _TOKEN_RE.sub('""', code)

        for entity_type, names in (
            ("import", _IMPORT_RE.findall(code) + _REQUIRE_RE.findall(code)),
            ("function", _FUNCTION_RE.findall(bare) + _ARROW_NAME_RE.findall(bare)),
            ("class", _CLASS_RE.findall(bare)),
            ("env_ref", _env_refs(code)),
        ):
            for name in dict.fromkeys(names):
                result.entities.append(ExtractedEntity(
                    name=name, entity_type=entity_type,
                    context_snippet=f"{entity_type} {name} in {path.name}",
                ))
        return result


def _env_refs(code: str) -> list[str]:
    refs: list[str] = []
    for m in _ENV_RE.finditer(code):
        name = m[1] or m[2] or m[3]
        if m[0].startswith("import.meta") and name in _VITE_BUILTINS:
            continue
        if not _ENV_WRITE_RE.match(code, m.end()):
            refs.append(name)
    for m in _DESTRUCTURE_RE.finditer(code):
        for part in m[1].split(","):
            # `{ PORT = 3000, DB_URL: url, ...rest }`
            name = re.split(r"[:=]", part)[0].strip()
            if re.fullmatch(r"[A-Za-z_]\w*", name):
                refs.append(name)
    return refs
