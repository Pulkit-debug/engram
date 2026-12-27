"""Python AST extractor — uses the standard library, no tree-sitter required.

Why ast over tree-sitter for Python: ast.parse is correct, fast, and ships
with Python. tree-sitter-python is great for incremental editor use; we're
doing batch indexing, so ast wins on simplicity.
"""

from __future__ import annotations

import ast
import re
import warnings
from pathlib import Path

from engram.extractors.base import (
    BaseExtractor,
    ExtractedEntity,
    ExtractionResult,
)


# Fallback for files ast cannot parse (Python 2, templates).
_ENV_READ_RE = re.compile(
    r"(?:\bos\.)?(?:\bgetenv\s*\(|\benviron(?:\.get\s*\(|\.pop\s*\(|\s*\[))\s*[\"']([A-Za-z_]\w*)[\"']"
    r"(?!\s*\]\s*=[^=])")


class PythonExtractor(BaseExtractor):
    def extract(self, path: Path, content: str) -> ExtractionResult:
        result = ExtractionResult(file_path=str(path))
        result.technologies.append("python")

        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")  # the code's own SyntaxWarnings
                nodes = list(ast.walk(ast.parse(content, filename=str(path))))
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            _emit(result, path, "env_ref", _ENV_READ_RE.findall(content))
            return result

        env_refs: list[str] = []
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _emit(result, path, "function", [node.name])
            elif isinstance(node, ast.ClassDef):
                _emit(result, path, "class", [node.name])
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    _emit(result, path, "import", [alias.name], alias.asname or "")
            elif isinstance(node, ast.ImportFrom):
                mod = "." * node.level + (node.module or "")
                for alias in node.names:
                    full = f"{mod}.{alias.name}" if node.module else f"{mod}{alias.name}"
                    _emit(result, path, "import", [full], alias.asname or "")
            elif name := _env_name(node):
                env_refs.append(name)
        _emit(result, path, "env_ref", list(dict.fromkeys(env_refs)))
        return result


def _emit(result: ExtractionResult, path: Path, entity_type: str, names: list[str],
          value: str = "") -> None:
    for name in names:
        result.entities.append(ExtractedEntity(
            name=name, entity_type=entity_type, value=value,
            context_snippet=f"{entity_type} {name} in {path.name}"))


def _is_environ(node: ast.AST) -> bool:
    """os.environ, or environ after `from os import environ`."""
    return (isinstance(node, ast.Attribute) and node.attr == "environ") or (
        isinstance(node, ast.Name) and node.id == "environ")


def _env_name(node: ast.AST) -> str:
    """The variable read by os.getenv(X), os.environ[X], os.environ.get(X) or `X in os.environ`."""
    key: ast.AST | None = None
    if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and _is_environ(node.value):
        key = node.slice
    elif isinstance(node, ast.Call) and (node.args or node.keywords):
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name == "getenv" or (isinstance(func, ast.Attribute) and _is_environ(func.value)
                                and name in ("get", "pop", "setdefault")):
            key = node.args[0] if node.args else next(
                (k.value for k in node.keywords if k.arg == "key"), None)
    elif isinstance(node, ast.Compare) and len(node.ops) == 1 \
            and isinstance(node.ops[0], (ast.In, ast.NotIn)) and _is_environ(node.comparators[0]):
        key = node.left
    return key.value if isinstance(key, ast.Constant) and isinstance(key.value, str) else ""
