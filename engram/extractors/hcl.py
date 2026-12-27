"""A small, tolerant HCL2 reader.

It returns the block tree with each attribute's expression as source text, which
is all the Terraform extractor needs, and it understands what a regex cannot:
heredocs, comments, `${}` inside strings, one-line blocks and nested blocks.
Broken input yields whatever could be read instead of an exception.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_IDENT_RE = re.compile(r"[A-Za-z_][\w-]*")
_HEREDOC_RE = re.compile(r"<<-?\s*([A-Za-z_][\w-]*)[^\S\n]*\n")
_OPEN, _CLOSE = "([{", ")]}"
# These only exist at the top level, so one at column 0 inside another block
# means the block above it was never closed.
_TOP_LEVEL_RE = re.compile(
    r"(?:resource|data|module|variable|output|locals|provider|terraform)\b[^\n=]*\{")


@dataclass
class Block:
    type: str
    labels: list[str] = field(default_factory=list)
    attrs: dict[str, str] = field(default_factory=dict)
    blocks: list["Block"] = field(default_factory=list)

    def expressions(self) -> list[str]:
        """Every attribute expression in this block, including nested blocks."""
        out: list[str] = []
        stack = [self]
        while stack:
            block = stack.pop()
            out.extend(block.attrs.values())
            stack.extend(reversed(block.blocks))
        return out

    def child(self, type_: str) -> "Block | None":
        return next((b for b in self.blocks if b.type == type_), None)


def parse(text: str) -> Block:
    """The file as one unnamed block: top-level blocks plus, for .tfvars, attributes."""
    root = Block("")
    stack = [root]
    i, n = 0, len(text)
    while True:
        i = _skip_space(text, i)
        if i >= n:
            return root
        if text[i] == "}":
            if len(stack) > 1:
                stack.pop()
            i += 1
            continue
        if len(stack) > 1 and text[i - 1] == "\n" and _TOP_LEVEL_RE.match(text, i):
            stack = [root]
        m = _IDENT_RE.match(text, i)
        if not m:
            i = _skip_junk(text, i)
            continue
        name, i = m.group(), m.end()
        labels: list[str] = []
        while True:
            i = _skip_blank(text, i)
            if i < n and text[i] == '"':
                end = _string_end(text, i)
                labels.append(text[i + 1:end - 1])
                i = end
            elif label := _IDENT_RE.match(text, i):
                labels.append(label.group())
                i = label.end()
            else:
                break
        if i < n and text[i] == "{":
            block = Block(name, labels)
            stack[-1].blocks.append(block)
            stack.append(block)
            i += 1
        elif i < n and text[i] == "=" and text[i:i + 2] != "==" and not labels:
            end = _expression_end(text, i + 1)
            stack[-1].attrs[name] = text[i + 1:end].strip()
            i = end
        else:
            i = _skip_junk(text, i)


def code_of(expr: str) -> str:
    """The expression with string literals and comments removed. Interpolations stay."""
    out: list[str] = []
    i, n = 0, len(expr)
    while i < n:
        ch = expr[i]
        if ch == '"':
            end = _string_end(expr, i)
            out.append(" " + _interpolations(expr[i + 1:end - 1]) + " ")
            i = end
        elif ch == "<" and (m := _HEREDOC_RE.match(expr, i)):
            end = _heredoc_end(expr, m)
            out.append(" " + _interpolations(expr[m.end():end]) + " ")
            i = end
        elif (end := _comment_end(expr, i)) != i:
            i = end
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def string_value(expr: str) -> str | None:
    """The text of a plain quoted string, interpolation left as written."""
    expr = expr.strip()
    if len(expr) >= 2 and expr[0] == '"' and expr[-1] == '"' and _string_end(expr, 0) == len(expr):
        return expr[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return None


def object_entries(expr: str) -> dict[str, str]:
    """`key = expr` pairs of the object literals in an expression, so that both
    `{ Name = "x" }` and `merge(local.tags, { Name = "x" })` work."""
    out: dict[str, str] = {}
    i, n = 0, len(expr)
    while i < n:
        if (end := _comment_end(expr, i)) != i:
            i = end
            continue
        key = ""
        if expr[i] == '"':
            end = _string_end(expr, i)
            key = expr[i + 1:end - 1]
        elif m := _IDENT_RE.match(expr, i):
            key, end = m.group(), m.end()
        if not key:
            i = max(end, i + 1)
            continue
        j = _skip_blank(expr, end)
        if j < n and expr[j] in "=:" and expr[j:j + 2] not in ("==", "=>"):
            stop = _expression_end(expr, j + 1)
            out.setdefault(key, expr[j + 1:stop].strip())
            # Step into a nested object, over anything else.
            i = j + 1 if "{" in expr[j + 1:stop] else max(stop, j + 1)
        else:
            i = end
    return out


# ---------------------------------------------------------------------------
# Scanner.
# ---------------------------------------------------------------------------

def _comment_end(s: str, i: int) -> int:
    """Index after the comment starting at i, or i if there is none."""
    if s[i] == "#" or s.startswith("//", i):
        nl = s.find("\n", i)
        return len(s) if nl == -1 else nl
    if s.startswith("/*", i):
        end = s.find("*/", i + 2)
        return len(s) if end == -1 else end + 2
    return i


def _skip_space(s: str, i: int) -> int:
    while i < len(s):
        if s[i].isspace() or s[i] in ",;":
            i += 1
        elif (end := _comment_end(s, i)) != i:
            i = end
        else:
            break
    return i


def _skip_blank(s: str, i: int) -> int:
    while i < len(s) and s[i] in " \t":
        i += 1
    return i


def _skip_junk(s: str, i: int) -> int:
    """Move past something unreadable, up to the end of the line or the next brace."""
    if s[i] == "{":
        return max(_expression_end(s, i), i + 1)
    i = _string_end(s, i) if s[i] == '"' else i + 1
    while i < len(s) and s[i] not in "\n{}":
        i = _string_end(s, i) if s[i] == '"' else i + 1
    return i


def _string_end(s: str, i: int) -> int:
    """Index after the closing quote of the string starting at i. A quoted string
    never spans lines, which stops a stray quote from swallowing the file."""
    i += 1
    while i < len(s):
        ch = s[i]
        if ch == "\\":
            i += 2
        elif ch == '"':
            return i + 1
        elif ch == "\n":
            return i
        elif ch in "$%" and s.startswith("{", i + 1) and s[i - 1] != ch:
            i = _template_end(s, i + 2)
        else:
            i += 1
    return len(s)


def _template_end(s: str, i: int) -> int:
    """Index after the `}` closing the `${` whose body starts at i."""
    depth = 1
    start = i
    while i < len(s) and depth:
        ch = s[i]
        if ch == '"':
            i = _string_end(s, i)
            continue
        depth += (ch == "{") - (ch == "}")
        i += 1
        if i - start > 4000:  # never closed
            return start
    return i


def _heredoc_end(s: str, m: re.Match[str]) -> int:
    end = re.compile(rf"^[ \t]*{re.escape(m.group(1))}[ \t]*$", re.MULTILINE).search(s, m.end())
    return end.end() if end else len(s)


def _expression_end(s: str, i: int) -> int:
    depth = 0
    while i < len(s):
        ch = s[i]
        if ch == '"':
            i = _string_end(s, i)
            continue
        if ch == "<" and (m := _HEREDOC_RE.match(s, i)):
            i = _heredoc_end(s, m)
            continue
        if (end := _comment_end(s, i)) != i:
            i = end
            continue
        if ch in _OPEN:
            depth += 1
        elif ch in _CLOSE:
            if depth == 0:
                return i
            depth -= 1
        elif depth == 0 and ch in "\n,":
            return i
        elif ch == "\n" and _TOP_LEVEL_RE.match(s, i + 1):
            return i + 1
        i += 1
    return i


def _interpolations(s: str) -> str:
    """The code inside every ${...} and %{...} of a string body."""
    out: list[str] = []
    i = 0
    while i < len(s) - 1:
        if s[i] in "$%" and s[i + 1] == "{":
            if i and s[i - 1] == s[i]:  # $${ is an escaped literal
                i += 2
                continue
            end = _template_end(s, i + 2)
            out.append(code_of(s[i + 2:end - 1]))
            i = max(end, i + 2)
        else:
            i += 1
    return " ; ".join(out)
