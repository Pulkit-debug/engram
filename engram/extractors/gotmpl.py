"""Enough of Go templates to read a Helm chart without helm.

A chart's names, selectors and references are all `{{ }}` expressions, so without
evaluating them a chart contributes nothing to the graph. This renders with the
chart's default values. It is a reader, not a renderer: a block switched off by
default (`if .Values.ingress.enabled`) is still included, because production may
well switch it on. Anything unsupported becomes UNKNOWN instead of a guess.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable

import yaml


UNKNOWN_TEXT = "__unknown__"


class _Unknown:
    def __str__(self) -> str:
        return UNKNOWN_TEXT


UNKNOWN = _Unknown()

_MAX_STEPS = 50_000
_MAX_DEPTH = 25

# A string inside an action may contain }}: {{`{{ $labels.job }}`}} is literal text.
_ACTION_RE = re.compile(
    r"\{\{(-\s)?((?:/\*.*?\*/|\"(?:\\.|[^\"\\])*\"|`[^`]*`|[^\"`])*?)(\s-)?\}\}", re.DOTALL)
_TOKEN_RE = re.compile(
    r'\s*(?:(?P<str>"(?:\\.|[^"\\])*"|`[^`]*`|\'(?:\\.|[^\'\\])*\')'
    r"|(?P<num>-?\d+(?:\.\d+)?)(?![\w.])"
    r"|(?P<var>\$\w*(?:\.\w+)*)"
    r"|(?P<field>\.(?:\w+(?:\.\w+)*)?)"
    r"|(?P<ident>[A-Za-z_]\w*)"
    r"|(?P<op>:=|=|\||\(|\)|,))")


class TemplateError(Exception):
    pass


# ---------------------------------------------------------------------------
# Parsing.
# ---------------------------------------------------------------------------

Node = tuple  # ("text", str) | ("action", tokens) | ("if"|"range"|"with", branches, else)


def parse(source: str) -> tuple[list[Node], dict[str, list[Node]]]:
    """(nodes, defines). `define` blocks are pulled out by name."""
    pieces: list[tuple[str, str]] = []
    pos, trim_next = 0, False
    for m in _ACTION_RE.finditer(source):
        text = source[pos:m.start()]
        if trim_next:
            text = text.lstrip()
        if m[1]:
            text = text.rstrip()
        pieces.append(("text", text))
        pieces.append(("action", m[2].strip()))
        pos, trim_next = m.end(), bool(m[3])
    tail = source[pos:]
    pieces.append(("text", tail.lstrip() if trim_next else tail))

    defines: dict[str, list[Node]] = {}
    index = 0

    def block() -> tuple[list[Node], str]:
        """Nodes up to the matching else/end, and that action."""
        nonlocal index
        nodes: list[Node] = []
        while index < len(pieces):
            kind, body = pieces[index]
            index += 1
            if kind == "text":
                if body:
                    nodes.append(("text", body))
                continue
            word = body.split(None, 1)[0] if body else ""
            if word == "end" or word == "else":
                return nodes, body
            if not body or body.startswith("/*"):
                continue
            rest = body[len(word):].strip()
            if word in ("if", "with", "range"):
                nodes.append(conditional(word, rest))
            elif word in ("define", "block"):
                inner, _end = block()
                defines[rest.split()[0].strip("\"'`") if rest else ""] = inner
            elif word not in ("break", "continue"):
                nodes.append(("action", tokenize(body)))
        return nodes, "end"

    def conditional(word: str, rest: str) -> Node:
        branches = []
        condition = rest
        while True:
            body, stop = block()
            branches.append((tokenize(condition), body))
            tail = stop[4:].strip() if stop.startswith("else") else None
            if tail is None:
                return (word, branches, None)
            if tail.startswith(("if ", "with ")):
                condition = tail.split(None, 1)[1]
                continue
            other, _end = block()
            return (word, branches, other)

    nodes: list[Node] = []
    while index < len(pieces):
        part, _stray = block()
        nodes += part
    return nodes, defines


def tokenize(source: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pos = 0
    source = source.rstrip()
    while pos < len(source):
        m = _TOKEN_RE.match(source, pos)
        if not m or m.end() == pos:
            return [("bad", source)]
        # `(expr).field` reads a field of the result.
        if m.lastgroup == "field" and tokens and tokens[-1] == ("op", ")") and m.start("field") == pos:
            tokens.append(("select", m["field"]))
        else:
            tokens.append((m.lastgroup or "", m[m.lastgroup or 0]))
        pos = m.end()
    return tokens


# ---------------------------------------------------------------------------
# Evaluation.
# ---------------------------------------------------------------------------

class Renderer:
    def __init__(self, defines: dict[str, list[Node]],
                 missing: Callable[[str], Any] = lambda name: UNKNOWN) -> None:
        self.defines = defines
        self.missing = missing          # value of an include nobody defines
        self.steps = 0
        self.depth = 0

    def render(self, nodes: list[Node], dot: Any, scope: dict[str, Any] | None = None,
               *, strict: bool = False) -> str:
        """strict: follow conditions exactly, as needed inside name helpers."""
        self.depth += 1
        try:
            if self.depth > _MAX_DEPTH:
                raise TemplateError("nesting too deep")
            return self._render(nodes, dot, {"$": dot} if scope is None else scope, strict)
        finally:
            self.depth -= 1

    def _render(self, nodes: list[Node], dot: Any, scope: dict[str, Any], strict: bool) -> str:
        out: list[str] = []
        for node in nodes:
            self.steps += 1
            if self.steps > _MAX_STEPS:
                raise TemplateError("template too large")
            kind = node[0]
            if kind == "text":
                out.append(node[1])
            elif kind == "action":
                out.append(self._action(node[1], dot, scope))
            elif kind == "range":
                out.append(self._range(node, dot, scope, strict))
            else:
                out.append(self._conditional(node, dot, scope, strict))
        return "".join(out)

    def _action(self, tokens: list[tuple[str, str]], dot: Any, scope: dict[str, Any]) -> str:
        if len(tokens) > 2 and tokens[0][0] == "var" and tokens[1] in (("op", ":="), ("op", "=")):
            scope[tokens[0][1]] = self.evaluate(tokens[2:], dot, scope)
            return ""
        return to_text(self.evaluate(tokens, dot, scope))

    def _conditional(self, node: Node, dot: Any, scope: dict[str, Any], strict: bool) -> str:
        word, branches, other = node
        for tokens, body in branches:
            name, tokens = _assignment(tokens)
            value = self.evaluate(tokens, dot, scope)
            if name:
                scope[name] = value
            if truthy(value):
                return self.render(body, value if word == "with" else dot, scope, strict=strict)
        if other is not None:
            return self.render(other, dot, scope, strict=strict)
        if word == "if" and not strict:
            for _tokens, body in branches:
                if _has_lines(body):            # `if A }}{{ fail }}{{ else if B }}...` means B
                    return self.render(body, dot, scope, strict=strict)
        return ""

    def _range(self, node: Node, dot: Any, scope: dict[str, Any], strict: bool) -> str:
        _word, branches, other = node
        tokens, body = branches[0]
        names = [t[1] for t in tokens if t[0] == "var"] if ("op", ":=") in tokens else []
        if names:
            split = tokens.index(("op", ":="))
            names, tokens = names[:sum(t[0] == "var" for t in tokens[:split])], tokens[split + 1:]
        value = self.evaluate(tokens, dot, scope)
        pairs: list[tuple[Any, Any]] = []
        if isinstance(value, dict):
            pairs = sorted(value.items(), key=lambda kv: str(kv[0]))
        elif isinstance(value, (list, tuple)):
            pairs = list(enumerate(value))
        if not pairs:
            return self.render(other, dot, scope, strict=strict) if other else ""
        out = []
        for key, item in pairs[:50]:
            if len(names) == 2:
                scope[names[0]], scope[names[1]] = key, item
            elif names:
                scope[names[0]] = item
            out.append(self.render(body, item, scope, strict=strict))
        return "".join(out)

    def evaluate(self, tokens: list[tuple[str, str]], dot: Any, scope: dict[str, Any]) -> Any:
        value, end = self._pipeline(tokens, 0, dot, scope)
        return value if end == len(tokens) else UNKNOWN

    def _pipeline(self, tokens: list, i: int, dot: Any, scope: dict) -> tuple[Any, int]:
        value: Any = None
        first = True
        while True:
            args: list[Any] = []
            func = ""
            start = i
            while i < len(tokens) and tokens[i] not in (("op", "|"), ("op", ")")):
                kind, text = tokens[i]
                if kind == "ident" and text not in ("true", "false", "nil"):
                    if i == start:
                        func = text
                    else:
                        args.append(self._call(text, [], scope))
                    i += 1
                    continue
                if (kind, text) == ("op", "("):
                    arg, i = self._pipeline(tokens, i + 1, dot, scope)
                    i += 1
                    while i < len(tokens) and tokens[i][0] == "select":
                        arg = _lookup(arg, tokens[i][1])
                        i += 1
                    args.append(arg)
                    continue
                args.append(self._operand(kind, text, dot, scope))
                i += 1
            if not first:
                args.append(value)
            value = self._call(func, args, scope) if func else (args[0] if args else None)
            first = False
            if i < len(tokens) and tokens[i] == ("op", "|"):
                i += 1
                continue
            return value, i

    def _operand(self, kind: str, text: str, dot: Any, scope: dict[str, Any]) -> Any:
        if kind == "str":
            if text[0] == "`":
                return text[1:-1]
            try:
                return json.loads('"' + text[1:-1] + '"')
            except ValueError:
                return text[1:-1]
        if kind == "num":
            return float(text) if "." in text else int(text)
        if kind == "field":
            return _lookup(dot, text)
        if kind == "var":
            name, _sep, rest = text.partition(".")
            return _lookup(scope.get(name), "." + rest)
        return {"true": True, "false": False, "nil": None}.get(text, UNKNOWN)

    def _call(self, func: str, args: list[Any], scope: dict[str, Any]) -> Any:
        if func in ("include", "template") and args:
            name = to_text(args[0])
            nodes = self.defines.get(name)
            if nodes is None:
                return self.missing(name)
            return self.render(nodes, args[1] if len(args) > 1 else None, strict=True)
        if func == "tpl" and args:
            if not isinstance(args[0], str):
                return UNKNOWN
            nodes, _defines = parse(args[0])
            return self.render(nodes, args[1] if len(args) > 1 else None, strict=True)
        handler = _FUNCTIONS.get(func)
        if handler is None:
            return UNKNOWN
        try:
            return handler(*args)
        except (TypeError, ValueError, KeyError, IndexError, AttributeError, OverflowError):
            return UNKNOWN


def _has_lines(nodes: list[Node]) -> bool:
    """Whether a block holds YAML lines, as opposed to a word in the middle of one."""
    return any("\n" in n[1] if n[0] == "text" else n[0] != "action" and any(
        _has_lines(body) for _tokens, body in n[1]) for n in nodes)


def _assignment(tokens: list[tuple[str, str]]) -> tuple[str, list[tuple[str, str]]]:
    if len(tokens) > 2 and tokens[0][0] == "var" and tokens[1] == ("op", ":="):
        return tokens[0][1], tokens[2:]
    return "", tokens


def _lookup(value: Any, path: str) -> Any:
    for key in path.split("."):
        if not key:
            continue
        if value is UNKNOWN:
            return UNKNOWN
        value = value.get(key) if isinstance(value, dict) else None
    return value


def truthy(value: Any) -> bool:
    return value is UNKNOWN or bool(value)


def to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list, tuple)):
        return _to_yaml(value)
    return str(value)


def _to_yaml(value: Any) -> str:
    if value is UNKNOWN:
        return UNKNOWN_TEXT
    if value is None or value == {} or value == []:
        # Helm prints {} or null here. In a block that is only included because we
        # ignore its condition, that would land in the middle of a mapping.
        return ""
    return yaml.safe_dump(_plain(value), default_flow_style=False, sort_keys=False).removesuffix(
        "...\n").rstrip("\n")


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value if value is None or isinstance(value, (str, int, float, bool)) else str(value)


def _indent(n: int, text: Any) -> str:
    return "\n".join(" " * int(n) + line for line in to_text(text).split("\n"))


def _printf(fmt: str, *args: Any) -> Any:
    if any(a is UNKNOWN for a in args):
        return UNKNOWN
    rest = list(args)

    def one(m: re.Match[str]) -> str:
        if m[0] == "%%":
            return "%"
        text = to_text(rest.pop(0)) if rest else ""
        return json.dumps(text) if m[0].endswith("q") else text

    return re.sub(r"%%|%[-+#0-9.]*[a-zA-Z]", one, fmt)


def _known(fn: Callable[..., Any]) -> Callable[..., Any]:
    """An unknown argument makes the result unknown."""
    return lambda *a: UNKNOWN if any(x is UNKNOWN for x in a) else fn(*a)


def _merge(*maps: Any) -> dict:
    out: dict = {}
    for m in reversed(maps):
        out.update(m if isinstance(m, dict) else {})
    return out


def _trunc(n: int, s: Any) -> str:
    return to_text(s)[:n] if n >= 0 else to_text(s)[n:]


def _contains(needle: Any, text: Any) -> bool:
    return to_text(needle) in to_text(text)


def _compare(op: Callable[[Any, Any], bool]) -> Callable[..., Any]:
    return _known(lambda a, b: op(a, b))


_FUNCTIONS: dict[str, Callable[..., Any]] = {
    "default": lambda d, v=None: v if v is not UNKNOWN and v else d,
    "coalesce": lambda *a: next((x for x in a if truthy(x)), None),
    "ternary": lambda a, b, cond: a if truthy(cond) else b,
    "required": lambda _msg, v=None: v,
    "empty": _known(lambda v=None: not v),
    "and": lambda *a: next((x for x in a if not truthy(x)), a[-1]),
    "or": lambda *a: next((x for x in a if truthy(x)), a[-1]),
    "not": _known(lambda v=None: not v),
    "eq": _known(lambda a, *b: any(a == x for x in b)),
    "ne": _compare(lambda a, b: a != b),
    "lt": _compare(lambda a, b: a < b),
    "le": _compare(lambda a, b: a <= b),
    "gt": _compare(lambda a, b: a > b),
    "ge": _compare(lambda a, b: a >= b),
    "printf": _printf,
    "print": _known(lambda *a: "".join(map(to_text, a))),
    "quote": lambda *a: " ".join(json.dumps(to_text(x)) for x in a),
    "squote": lambda *a: " ".join("'" + to_text(x) + "'" for x in a),
    "toString": lambda v=None: v if v is UNKNOWN else to_text(v),
    "toYaml": _to_yaml,
    "toJson": lambda v: UNKNOWN if v is UNKNOWN else json.dumps(_plain(v)),
    "toRawJson": lambda v: UNKNOWN if v is UNKNOWN else json.dumps(_plain(v)),
    "fromYaml": _known(lambda s: yaml.safe_load(s)),
    "fromYamlArray": _known(lambda s: yaml.safe_load(s)),
    "fromJson": _known(lambda s: json.loads(s)),
    "fromJsonArray": _known(lambda s: json.loads(s)),
    "indent": _indent,
    "nindent": lambda n, s: "\n" + _indent(n, s),
    "trunc": _known(_trunc),
    "trim": _known(lambda s: to_text(s).strip()),
    "trimSuffix": _known(lambda x, s: to_text(s).removesuffix(to_text(x))),
    "trimPrefix": _known(lambda x, s: to_text(s).removeprefix(to_text(x))),
    "trimAll": _known(lambda x, s: to_text(s).strip(to_text(x))),
    "lower": _known(lambda s: to_text(s).lower()),
    "upper": _known(lambda s: to_text(s).upper()),
    "title": _known(lambda s: to_text(s).title()),
    "replace": _known(lambda a, b, s: to_text(s).replace(to_text(a), to_text(b))),
    "regexReplaceAll": _known(lambda p, s, r: re.sub(p, r.replace("${", "\\g<").replace("}", ">"), s)),
    "contains": _known(_contains),
    "hasPrefix": _known(lambda p, s: to_text(s).startswith(to_text(p))),
    "hasSuffix": _known(lambda p, s: to_text(s).endswith(to_text(p))),
    "join": _known(lambda sep, xs: to_text(sep).join(map(to_text, xs))),
    "splitList": _known(lambda sep, s: to_text(s).split(to_text(sep))),
    "list": lambda *a: list(a),
    "tuple": lambda *a: list(a),
    "append": _known(lambda xs, x: [*xs, x]),
    "concat": _known(lambda *xs: [y for x in xs for y in x or []]),
    "first": _known(lambda xs: xs[0]),
    "last": _known(lambda xs: xs[-1]),
    "has": _known(lambda x, xs: x in (xs or [])),
    "len": _known(len),
    "dict": lambda *a: {to_text(a[i]): a[i + 1] for i in range(0, len(a) - 1, 2)},
    "get": _known(lambda m, k: m.get(k)),
    "hasKey": _known(lambda m, k: k in (m or {})),
    "keys": _known(lambda m: list(m)),
    "values": _known(lambda m: list(m.values())),
    "merge": _merge,
    "mergeOverwrite": lambda *a: _merge(*reversed(a)),
    "deepCopy": lambda v=None: v,
    "omit": _known(lambda m, *ks: {k: v for k, v in m.items() if k not in ks}),
    "pick": _known(lambda m, *ks: {k: v for k, v in m.items() if k in ks}),
    "index": _known(lambda c, *ks: _index(c, ks)),
    "int": _known(lambda v=0: int(float(v or 0))),
    "int64": _known(lambda v=0: int(float(v or 0))),
    "float64": _known(lambda v=0: float(v or 0)),
    "add": _known(lambda *a: sum(int(x or 0) for x in a)),
    "add1": _known(lambda v: int(v or 0) + 1),
    "sub": _known(lambda a, b: int(a) - int(b)),
    "until": _known(lambda n: list(range(min(int(n), 50)))),
    "kindIs": _known(lambda k, v=None: _kind(v) == k),
    "typeIs": _known(lambda k, v=None: _kind(v) == k),
    "lookup": lambda *a: {},
    "fail": lambda *a: "",
}


def _index(container: Any, keys: tuple) -> Any:
    for key in keys:
        if isinstance(container, dict):
            container = container.get(key)
        elif isinstance(container, list):
            container = container[key]
        else:
            return None
    return container


def _kind(value: Any) -> str:
    if value is None:
        return "invalid"
    if isinstance(value, bool):
        return "bool"
    return {str: "string", dict: "map", list: "slice", int: "int", float: "float64"}.get(
        type(value), "")
