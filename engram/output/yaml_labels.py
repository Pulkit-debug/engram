"""Add engram labels to the top-level metadata.labels of Kubernetes objects, and undo it.

Text is only ever inserted or removed at positions PyYAML reports, so comments, quoting,
order and line endings survive. metadata.labels is the only place touched: a label under
spec.selector or a pod template would change what the object selects, or restart it.
"""

from __future__ import annotations

import re
from typing import Any, Iterator

import yaml

from engram.output.source_edit import (
    OUR_LABELS, CannotEdit, cut, eol_before, line_end, line_start,
)

Identity = tuple[str, str, str]  # kind, name, namespace

_Loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
# Shaped like Kubernetes objects, but read by a client tool with its own schema.
_CLIENT_CONFIG = re.compile(
    r"^(eksctl\.io|k3d\.io|kind\.x-k8s\.io|skaffold|kustomize\.config\.k8s\.io|"
    r"kubeadm\.k8s\.io|backstage\.io)/")


def insert(text: str, wanted: dict[Identity, dict[str, str]]) -> tuple[str, dict[Identity, str]]:
    """Return the labelled text, and for each object left out, the reason."""
    refused: dict[Identity, str] = {}
    edits: list[tuple[int, str]] = []
    seen: set[Identity] = set()
    for obj, doc, shared in _objects(text):
        ident = _identity(obj)
        if ident not in wanted:
            continue
        seen.add(ident)
        try:
            edits.append(_insertion(text, obj, doc, shared, wanted[ident]))
        except CannotEdit as exc:
            refused[ident] = str(exc)
    for ident in wanted.keys() - seen:
        refused[ident] = "not found in the file as indexed"
    out = text
    for at, chunk in sorted(edits, reverse=True):
        out = out[:at] + chunk + out[at:]
    return out, refused


def strip(text: str) -> str:
    """Remove every engram label from metadata.labels, and the block if we made it."""
    spans: list[tuple[int, int]] = []
    for obj, _doc, _shared in _objects(text):
        pair = _get(_get(obj, "metadata", required=False), "labels", required=False, pair=True)
        if pair and isinstance(pair[1], yaml.MappingNode):
            spans += _removals(text, *pair)
    return cut(text, spans)


def check(before: str, after: str, wanted: dict[Identity, dict[str, str]]) -> None:
    """Refuse unless both parse to the same data apart from exactly the `wanted` labels."""
    try:
        old = list(yaml.load_all(before, Loader=_Loader))
        new = list(yaml.load_all(after, Loader=_Loader))
    except (yaml.YAMLError, ValueError) as exc:
        raise CannotEdit("the YAML does not load cleanly") from exc
    if not _equal([_scrub(d) for d in old], [_scrub(d) for d in new], {}):
        raise CannotEdit("the edit would change something other than labels")
    for doc in new:
        for obj in _data_objects(doc):
            meta = obj.get("metadata")
            labels = meta.get("labels") if isinstance(meta, dict) else None
            ours = {k: v for k, v in (labels or {}).items() if k in OUR_LABELS} \
                if isinstance(labels, dict) else {}
            ident = (_text(obj.get("kind")), _text((meta or {}).get("name")),
                     _text((meta or {}).get("namespace"))) if isinstance(meta, dict) else None
            if ours != wanted.get(ident, {}):  # type: ignore[arg-type]
                raise CannotEdit("the edit did not produce the intended labels")


# --- positions --------------------------------------------------------------------

def _objects(text: str) -> Iterator[tuple[yaml.MappingNode, yaml.MappingNode, set[int]]]:
    """Yield (object, its document, ids of nodes reached more than once through anchors)."""
    if re.search(r"\r(?!\n)|[\x85\u2028\u2029]", text):
        raise CannotEdit("unusual line endings")
    loader = yaml.SafeLoader(text)
    try:
        while loader.check_node():
            doc = loader.get_node()
            if not isinstance(doc, yaml.MappingNode):
                continue
            if _get(doc, "sops", required=False) is not None:
                raise CannotEdit("SOPS-encrypted: an edit would break its checksum")
            shared = _shared_nodes(doc)
            items = _get(doc, "items", required=False)
            if _scalar(doc, "kind").endswith("List") and isinstance(items, yaml.SequenceNode):
                for item in items.value:
                    if isinstance(item, yaml.MappingNode):
                        yield item, doc, shared
            else:
                yield doc, doc, shared
    except (yaml.YAMLError, RecursionError) as exc:
        raise CannotEdit("the YAML does not parse") from exc
    finally:
        loader.dispose()


def _shared_nodes(root: yaml.Node) -> set[int]:
    seen: set[int] = set()
    shared: set[int] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        if id(node) in seen:
            shared.add(id(node))
            continue
        seen.add(id(node))
        if isinstance(node, yaml.MappingNode):
            stack += [n for pair in node.value for n in pair]
        elif isinstance(node, yaml.SequenceNode):
            stack += node.value
    return shared


def _get(node: Any, key: str, *, required: bool = True, pair: bool = False) -> Any:
    if not isinstance(node, yaml.MappingNode):
        if required:
            raise CannotEdit(f"no {key} mapping")
        return None
    hits = [kv for kv in node.value if isinstance(kv[0], yaml.ScalarNode) and kv[0].value == key]
    if len(hits) > 1:
        raise CannotEdit(f"`{key}` appears twice")
    if not hits:
        if required:
            raise CannotEdit(f"no {key}")
        return None
    return hits[0] if pair else hits[0][1]


def _scalar(node: Any, key: str) -> str:
    value = _get(node, key, required=False)
    return value.value.strip() if isinstance(value, yaml.ScalarNode) else ""


def _identity(obj: yaml.MappingNode) -> Identity:
    meta = _get(obj, "metadata", required=False)
    return _scalar(obj, "kind"), _scalar(meta, "name"), _scalar(meta, "namespace")


def _insertion(
    text: str, obj: yaml.MappingNode, doc: yaml.MappingNode, shared: set[int],
    labels: dict[str, str],
) -> tuple[int, str]:
    if _CLIENT_CONFIG.match(_scalar(obj, "apiVersion")):
        raise CannotEdit("configuration for a client tool, not a cluster object")
    if _scalar(obj, "$patch") == "delete":
        raise CannotEdit("a kustomize patch that deletes the object")
    if obj is doc and _scalar(obj, "kind").endswith("List"):
        raise CannotEdit("a List is not an object that can carry labels")
    meta_key, meta = _get(obj, "metadata", pair=True)
    if id(meta) in shared or id(obj) in shared:
        raise CannotEdit("metadata is shared through a YAML anchor")
    if not isinstance(meta, yaml.MappingNode) or not meta.value:
        raise CannotEdit("metadata is not a mapping")
    pair = _get(meta, "labels", required=False, pair=True)

    if pair is None:
        if any(k.tag == "tag:yaml.org,2002:merge" for k, _ in meta.value):
            raise CannotEdit("metadata comes from a YAML merge, which may already set labels")
        if meta.flow_style:
            raise CannotEdit("metadata is written on one line and has no labels")
        at, column = _first_child_line(text, meta_key, meta)
        step = max(column - meta_key.start_mark.column, 1)
        eol = eol_before(text, at)
        return at, (" " * column + "labels:" + eol
                    + _label_lines(labels, " " * (column + step), eol))

    key, node = pair
    if id(node) in shared:
        raise CannotEdit("labels is a YAML anchor used elsewhere, where the new labels "
                         "would show up too (often in a selector)")
    if not isinstance(node, yaml.MappingNode):
        raise CannotEdit("labels is empty or not a mapping")
    if node.flow_style:
        entries = ", ".join(f'"{k}": "{v}"' for k, v in sorted(labels.items()))
        if node.value:
            return node.value[0][0].start_mark.index, entries + ", "
        return text.index("{", node.start_mark.index) + 1, entries
    at, column = _first_child_line(text, key, node)
    return at, _label_lines(labels, " " * column, eol_before(text, at))


def _label_lines(labels: dict[str, str], indent: str, eol: str) -> str:
    return "".join(f'{indent}{k}: "{v}"{eol}' for k, v in sorted(labels.items()))


def _first_child_line(
    text: str, key: yaml.Node, block: yaml.MappingNode,
) -> tuple[int, int]:
    """Start of the line right below `key:`, and the column its children sit at."""
    child = block.value[0][0].start_mark
    child_line = line_start(text, child.index)
    at = line_end(text, key.end_mark.index)
    if at > child_line or text[child_line:child.index].strip(" "):
        raise CannotEdit("unusual YAML layout")
    return at, child.column


def _removals(
    text: str, key: yaml.Node, node: yaml.MappingNode,
) -> list[tuple[int, int]]:
    ours = [i for i, (k, _) in enumerate(node.value)
            if isinstance(k, yaml.ScalarNode) and k.value in OUR_LABELS]
    if not ours:
        return []
    pairs = node.value
    if node.flow_style:
        spans = []
        for i in ours:
            start, end = pairs[i][0].start_mark.index, pairs[i][1].end_mark.index
            if i + 1 < len(pairs):
                end = pairs[i + 1][0].start_mark.index
            elif keep := [j for j in range(i) if j not in ours]:
                start = pairs[keep[-1]][1].end_mark.index
            spans.append((start, end))
        return spans

    spans = []
    for i in ours:
        k, v = pairs[i]
        start, end = line_start(text, k.start_mark.index), line_end(text, v.end_mark.index)
        rest = text[v.end_mark.index:end]
        if text[start:k.start_mark.index].strip(" ") or rest.strip():
            raise CannotEdit(f"line {k.start_mark.line + 1}: other text shares the line "
                             "with an engram label")
        spans.append((start, end))
    top = line_start(text, key.start_mark.index)
    last = max(end for _, end in spans)
    alone = cut(text[top:last], [(s - top, e - top) for s, e in spans])
    if len(ours) == len(pairs) and alone.strip() == "labels:" and alone.startswith(" "):
        return [(top, last)]
    return spans


# --- data -------------------------------------------------------------------------

def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _data_objects(doc: Any) -> list[dict]:
    if not isinstance(doc, dict):
        return []
    items = doc.get("items")
    if str(doc.get("kind", "")).endswith("List") and isinstance(items, list):
        return [i for i in items if isinstance(i, dict)]
    return [doc]


def _scrub(doc: Any) -> Any:
    """A copy without engram labels in metadata.labels. Anywhere else they stay visible."""
    if not isinstance(doc, dict):
        return doc
    if str(doc.get("kind", "")).endswith("List") and isinstance(doc.get("items"), list):
        return {**doc, "items": [_scrub(i) for i in doc["items"]]}
    meta = doc.get("metadata")
    labels = meta.get("labels") if isinstance(meta, dict) else None
    if not isinstance(labels, dict) or (labels and not OUR_LABELS.intersection(labels)):
        return doc
    rest = {k: v for k, v in labels.items() if k not in OUR_LABELS}
    bare = {k: v for k, v in meta.items() if k != "labels"}
    return {**doc, "metadata": {**bare, "labels": rest} if rest else bare}


def _equal(a: Any, b: Any, seen: dict[tuple[int, int], bool]) -> bool:
    """Deep equality that visits each aliased pair once, so nested anchors stay cheap."""
    if type(a) is not type(b):
        return False
    if not isinstance(a, (dict, list)):
        return a == b or (a != a and b != b)
    pair = (id(a), id(b))
    if pair in seen:
        return True
    seen[pair] = True
    if len(a) != len(b):
        return False
    if isinstance(a, list):
        return all(_equal(x, y, seen) for x, y in zip(a, b))
    return a.keys() == b.keys() and all(_equal(a[k], b[k], seen) for k in a)
