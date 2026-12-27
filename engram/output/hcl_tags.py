"""Add engram tags to Terraform resource blocks, and undo it.

A small HCL tokenizer finds the exact position of each resource's own `tags` map, so
strings, heredocs, comments and nested blocks cannot confuse the edit. Only a literal
`tags = { ... }` or a block without tags is edited. An expression such as
`merge(...)` or `var.tags` is left alone: its result is not visible in the source.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from engram.output.source_edit import (
    OUR_TAGS, CannotEdit, cut, eol_before, line_end, line_start,
)
from engram.output.tf_taggable import tag_argument_for

Identity = tuple[str, str]  # resource type, name

_TAG_ARGS = ("tags", "labels", "resource_labels")
_MAX_TAGS = 50  # AWS and Azure limit per resource
_MAX_TAGS_BY_TYPE = {"azurerm_key_vault_secret": 15}


@dataclass
class _Tok:
    kind: str  # id, str, heredoc, nl, comment, op
    start: int
    end: int
    text: str


@dataclass
class _Attr:
    name: str
    start: int
    value: list[_Tok]  # without comments and newlines at the edges


@dataclass
class _Block:
    kind: str
    labels: list[str]
    start: int
    open: int = 0   # index just past `{`
    close: int = 0  # index of `}`
    items: list["_Attr | _Block"] = field(default_factory=list)


@dataclass
class _Entry:
    name: str | None
    start: int
    end: int


def insert(text: str, wanted: dict[Identity, dict[str, str]]) -> tuple[str, dict[Identity, str]]:
    """Return the tagged text, and for each resource left out, the reason."""
    refused: dict[Identity, str] = {}
    edits: list[tuple[int, str]] = []
    seen: set[Identity] = set()
    for block in _resources(text):
        ident = (block.labels[0], block.labels[1])
        if ident not in wanted:
            continue
        seen.add(ident)
        try:
            edits.append(_insertion(text, block, wanted[ident]))
        except CannotEdit as exc:
            refused[ident] = str(exc)
    for ident in wanted.keys() - seen:
        refused[ident] = "not found in the file as indexed"
    out = text
    for at, chunk in sorted(edits, reverse=True):
        out = out[:at] + chunk + out[at:]
    return out, refused


def strip(text: str) -> str:
    """Remove every engram tag, and the `tags` argument itself if we made it."""
    spans: list[tuple[int, int]] = []
    for block in _resources(text):
        for item in block.items:
            if isinstance(item, _Attr) and item.name in _TAG_ARGS and _is_literal(item):
                spans += _removals(text, block, item)
    return cut(text, spans)


def check(before: str, after: str, wanted: dict[Identity, dict[str, str]]) -> None:
    """Refuse unless both have the same structure apart from exactly the `wanted` tags."""
    old, _ = _shape(before)
    new, ours = _shape(after)
    if old != new:
        raise CannotEdit("the edit would change something other than tags")
    if ours != {k: {n: f'"{v}"' for n, v in tags.items()} for k, tags in wanted.items()}:
        raise CannotEdit("the edit did not produce the intended tags")


# --- editing ----------------------------------------------------------------------

def _insertion(text: str, block: _Block, tags: dict[str, str]) -> tuple[int, str]:
    arg = tag_argument_for(f"tf:{block.labels[0]}")
    same = [i for i in block.items if (i.name if isinstance(i, _Attr) else i.kind) == arg]
    if any(isinstance(i, _Block) for i in same) or any(
            isinstance(i, _Block) and i.kind == "dynamic" and i.labels[:1] == [arg]
            for i in block.items):
        raise CannotEdit(f"{arg} is written as a block")
    if len(same) > 1:
        raise CannotEdit(f"`{arg}` is set twice")
    inline = ", ".join(f'"{k}" = "{v}"' for k, v in sorted(tags.items()))

    if same:
        attr = same[0]
        assert isinstance(attr, _Attr)
        if not _is_literal(attr):
            shown = " ".join(text[attr.value[0].start:attr.value[-1].end].split())
            raise CannotEdit(f"{arg} is an expression ({shown[:40]}), not a plain map")
        entries = _entries(attr.value)
        limit = _MAX_TAGS_BY_TYPE.get(block.labels[0], _MAX_TAGS)
        if len(entries) + len(tags) > limit:
            raise CannotEdit(f"already has {len(entries)} tags; the limit is {limit}")
        opened = attr.value[0].end
        first = next(t for t in attr.value[1:] if t.kind != "comment")
        if first.kind == "nl":
            at = line_end(text, opened)
            eol = eol_before(text, at)
            outer = _indent(text, attr.start)
            deeper = _indent(text, entries[0].start) if entries else outer + _step(text, block)
            # The blank line keeps `terraform fmt` from aligning our lines with theirs.
            return at, _tag_lines(tags, deeper, eol) + eol
        if entries:
            return entries[0].start, inline + ", "
        return opened, f" {inline} "

    body = text[block.open:block.close]
    if not block.items and not body.strip(" \t"):
        return block.open, f" {arg} = {{ {inline} }} "
    at = line_start(text, block.close)
    if at <= block.open or text[at:block.close].strip():
        raise CannotEdit("the resource block is written on one line")
    eol = eol_before(text, at)
    outer = _indent(text, block.start)
    step = _step(text, block)
    lines = _tag_lines(tags, outer + step * 2, eol)
    return at, f"{eol}{outer}{step}{arg} = {{{eol}{lines}{outer}{step}}}{eol}"


def _removals(text: str, block: _Block, attr: _Attr) -> list[tuple[int, int]]:
    entries = _entries(attr.value)
    ours = [i for i, e in enumerate(entries) if e.name in OUR_TAGS]
    if not ours:
        return []
    opened, closed = attr.value[0].end, attr.value[-1].start
    comments = [t for t in attr.value if t.kind == "comment"]
    multiline = "\n" in text[opened:entries[0].start]

    if len(ours) == len(entries) and not comments:
        if multiline:
            start, end = line_start(text, attr.start), line_end(text, closed)
            if text[start:attr.start].strip() or text[closed + 1:end].strip():
                raise CannotEdit(f"other text shares a line with the engram {attr.name}")
            above = line_start(text, start - 1)
            if text[above:start] in ("\n", "\r\n"):
                start = above
            return [(start, end)]
        if len(block.items) == 1 and "\n" not in text[block.open:block.close]:
            return [(attr.start - text[:attr.start].endswith(" "),
                     closed + 1 + text[closed + 1:].startswith(" "))]
        start, end = entries[0].start, entries[-1].end
        return [(start - text[:start].endswith(" "), end + text[end:].startswith(" "))]

    spans = []
    on_top = line_start(text, entries[0].start) == line_end(text, opened)
    for i in ours:
        e = entries[i]
        start, end = line_start(text, e.start), line_end(text, e.end)
        if text[start:e.start].strip() or not re.fullmatch(r"\s*,?\s*", text[e.end:end]):
            start, end = e.start, e.end
            if i + 1 < len(entries):
                end = entries[i + 1].start
            elif keep := [j for j in range(i) if j not in ours]:
                start = entries[keep[-1]].end
        elif on_top and ours[:i + 1] == list(range(i + 1)) and i + 1 not in ours:
            # The blank line that _insertion puts below our group.
            after = line_end(text, end)
            if text[end:after] in ("\n", "\r\n"):
                end = after
        if any(start <= c.start < end for c in comments):
            raise CannotEdit("a comment shares a line with an engram tag")
        spans.append((start, end))
    return spans


def _tag_lines(tags: dict[str, str], indent: str, eol: str) -> str:
    width = max(len(k) for k in tags)
    return "".join(f'{indent}"{k}"{" " * (width - len(k))} = "{v}"{eol}'
                   for k, v in sorted(tags.items()))


def _indent(text: str, pos: int) -> str:
    start = line_start(text, pos)
    return text[start:pos] if not text[start:pos].strip() else ""


def _step(text: str, block: _Block) -> str:
    """One indent level, as this block writes it."""
    outer = _indent(text, block.start)
    for item in block.items:
        inner = _indent(text, item.start)
        if len(inner) > len(outer) and inner.startswith(outer):
            return inner[len(outer):]
    return "  "


# --- reading ----------------------------------------------------------------------

def _is_literal(attr: _Attr) -> bool:
    """True for `{ k = v ... }`, false for any expression, including `{ for ... }`."""
    toks = attr.value
    if not toks or toks[0].text != "{":
        return False
    depth = 0
    for i, t in enumerate(toks):
        depth += (t.text in _OPEN) - (t.text in _CLOSE) if t.kind == "op" else 0
        if depth == 0:
            if i != len(toks) - 1:
                return False
            break
    words = [t for t in toks[1:] if t.kind not in ("nl", "comment")]
    return not (words[0].text == "for" and words[1].kind == "id")


def _entries(toks: list[_Tok]) -> list[_Entry]:
    """The key/value pairs of a literal map."""
    out: list[_Entry] = []
    i, last = 1, len(toks) - 1
    while i < last:
        if toks[i].kind in ("nl", "comment") or toks[i].text == ",":
            i += 1
            continue
        key = toks[i]
        name = None
        if key.kind == "id":
            name = key.text
        elif key.kind == "str" and "${" not in key.text and "%{" not in key.text:
            name = key.text[1:-1]
        i = _skip_value(toks, i, last, stop=("=", ":"))
        if i >= last or toks[i].text not in ("=", ":"):
            raise CannotEdit("could not read the existing map")
        i = _skip_value(toks, i + 1, last, stop=(",",))
        out.append(_Entry(name, key.start, _last_word(toks, i - 1).end))
    return out


def _last_word(toks: list[_Tok], i: int) -> _Tok:
    while toks[i].kind == "comment":
        i -= 1
    return toks[i]


def _skip_value(toks: list[_Tok], i: int, last: int, *, stop: tuple[str, ...]) -> int:
    depth = 0
    while i < last:
        t = toks[i]
        if depth == 0 and (t.kind == "nl" or t.kind == "op" and t.text in stop):
            break
        if t.kind == "op":
            depth += (t.text in _OPEN) - (t.text in _CLOSE)
        i += 1
    return i


def _resources(text: str) -> list[_Block]:
    return [b for b in _parse(text)
            if isinstance(b, _Block) and b.kind == "resource" and len(b.labels) == 2]


def _shape(text: str) -> tuple[list, dict[Identity, dict[str, str]]]:
    """Everything in the file except engram tags, and the engram tags on their own."""
    ours: dict[Identity, dict[str, str]] = {}

    def words(toks: list[_Tok]) -> str:
        return " ".join(t.text for t in toks if t.kind not in ("nl", "comment"))

    def item(i: "_Attr | _Block", owner: _Block | None) -> tuple | None:
        if isinstance(i, _Block):
            top = i if owner is None and i.kind == "resource" and len(i.labels) == 2 else None
            kids = [item(k, top) for k in i.items]
            return (i.kind, i.labels, [k for k in kids if k])
        if owner is None or i.name not in _TAG_ARGS or not _is_literal(i):
            return (i.name, words(i.value))
        rest = []
        mine = ours.setdefault((owner.labels[0], owner.labels[1]), {})
        entries = _entries(i.value)
        for e in entries:
            toks = [t for t in i.value if e.start <= t.start < e.end]
            if e.name in OUR_TAGS:
                mine[e.name] = words(toks[2:])
            else:
                rest.append(words(toks))
        # An empty map and no map mean the same to Terraform.
        return (i.name, rest) if rest else None

    shape = [item(b, None) for b in _parse(text)]
    return shape, {k: v for k, v in ours.items() if v}


_OPEN = frozenset("{[(")
_CLOSE = frozenset("}])")


def _parse(text: str) -> list["_Attr | _Block"]:
    toks = _tokenize(text)
    items, i = _body(toks, 0, top=True)
    if i != len(toks):
        raise CannotEdit("the HCL does not parse")
    return items


def _body(toks: list[_Tok], i: int, *, top: bool = False) -> tuple[list["_Attr | _Block"], int]:
    items: list[_Attr | _Block] = []
    while i < len(toks):
        t = toks[i]
        if t.kind in ("nl", "comment"):
            i += 1
            continue
        if t.text == "}" and not top:
            return items, i
        if t.kind != "id":
            raise CannotEdit("the HCL does not parse")
        if i + 1 < len(toks) and toks[i + 1].text == "=":
            i, value = _expression(toks, i + 2)
            items.append(_Attr(t.text, t.start, value))
            continue
        block = _Block(t.text, [], t.start)
        i += 1
        while i < len(toks) and toks[i].kind in ("id", "str"):
            block.labels.append(toks[i].text.strip('"'))
            i += 1
        if i >= len(toks) or toks[i].text != "{":
            raise CannotEdit("the HCL does not parse")
        block.open = toks[i].end
        block.items, i = _body(toks, i + 1)
        if i >= len(toks):
            raise CannotEdit("the HCL does not parse")
        block.close = toks[i].start
        items.append(block)
        i += 1
    if not top:
        raise CannotEdit("the HCL does not parse")
    return items, i


def _expression(toks: list[_Tok], i: int) -> tuple[int, list[_Tok]]:
    depth, value = 0, []
    while i < len(toks):
        t = toks[i]
        if depth == 0 and (t.kind == "nl" or t.text == "}" and t.kind == "op"):
            break
        if t.kind == "op":
            depth += (t.text in _OPEN) - (t.text in _CLOSE)
        value.append(t)
        i += 1
    while value and value[-1].kind == "comment":
        value.pop()
    if depth or not value:
        raise CannotEdit("the HCL does not parse")
    return i, value


_TOKEN = re.compile(
    r"(?P<space>[ \t\r]+)|(?P<nl>\n)|(?P<comment>#[^\n]*|//[^\n]*|/\*.*?\*/)"
    r"|(?P<heredoc><<-?(?P<mark>[^\W\d][\w-]*)[ \t]*\r?\n)|(?P<id>[^\W\d][\w-]*)"
    r"|(?P<op>==|!=|<=|>=|=>|&&|\|\||\.\.\.|[^\"])", re.DOTALL)


def _tokenize(text: str) -> list[_Tok]:
    out: list[_Tok] = []
    i = 1 if text.startswith("\ufeff") else 0
    while i < len(text):
        if text[i] == '"':
            end, kind = _string_end(text, i), "str"
        else:
            m = _TOKEN.match(text, i)
            assert m is not None
            end, kind = m.end(), m.lastgroup or "op"
            if m["heredoc"]:
                kind = "heredoc"
                closing = re.compile(rf"^[ \t]*{re.escape(m['mark'])}(?=[ \t]*\r?$)", re.MULTILINE)
                if not (stop := closing.search(text, end)):
                    raise CannotEdit("a heredoc is never closed")
                end = stop.end()
            elif kind == "comment" and text[end - 1] == "\r":
                end -= 1
        if kind != "space":
            out.append(_Tok(kind, i, end, text[i:end]))
        i = end
    return out


def _string_end(text: str, i: int) -> int:
    """The index just past the closing quote of the string that opens at `i`."""
    i += 1
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
        elif c == '"':
            return i + 1
        elif c == "\n":
            break
        elif c in "$%" and text.startswith("{", i + 1) and text[i - 1] != c:
            i = _template_end(text, i + 2)
        else:
            i += 1
    raise CannotEdit("a string is never closed")


def _template_end(text: str, i: int) -> int:
    depth = 1
    while i < len(text):
        c = text[i]
        if c == '"':
            i = _string_end(text, i)
            continue
        depth += (c == "{") - (c == "}")
        i += 1
        if depth == 0:
            return i
    raise CannotEdit("a template expression is never closed")
