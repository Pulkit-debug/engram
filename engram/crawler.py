"""Filesystem crawler: walks paths, runs extractors, writes the graph.

Indexing has two phases:
  1. Each new or changed file is read, extracted and written in small batches.
     Extraction happens outside the transaction, because a safety hook reads this
     database while we index.
  2. engram/linker.py works out everything that crosses files.

A file is skipped when the hash of its bytes is unchanged. Files that are gone
from disk are removed from the graph, but only when we are sure: a root that is
missing, or a directory we may not read, says nothing about the files in it.
"""

from __future__ import annotations

import codecs
import fnmatch
import hashlib
import json
import logging
import math
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator

from engram.db import transaction
from engram.extractors.base import ExtractionResult, best_environment, get_extractor
from engram.extractors.helm_ext import chart_for_template, clear_chart_cache
from engram.graph import (
    EntityRow, FileRow, ProjectRow, delete_file_and_dependents, entity_uid, resource_uid,
    upsert_entity, upsert_file, upsert_project, upsert_technology,
)
from engram.linker import FACTS_TABLE, environment_base, is_inside, link
from engram.redact import redact_text, redact_value
from engram.safety.blast_radius import infer_environment_from_path, tier_for_environment

if TYPE_CHECKING:
    from engram.config import Config

logger = logging.getLogger(__name__)

# Part of every content hash. Bump it when extractors change what they produce, so
# that the next `engram index` reads every file again.
_INDEX_VERSION = b"3"

_BATCH_FILES = 64
_BATCH_ROWS = 1500
_MAX_PROPERTY_NODES = 2000

_BINARY_EXT = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".svg",
    ".mp3", ".mp4", ".wav", ".avi", ".mov",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".exe", ".dll", ".so", ".dylib", ".o", ".a", ".class",
    ".woff", ".woff2", ".ttf", ".eot", ".pyc", ".pyo", ".whl",
    ".sqlite", ".db",
})
# The dotdirs that hold pipelines.
_VISIBLE_DOTDIRS = frozenset({".github", ".gitlab"})
# Generated, and often larger than everything else together.
_LOCK_FILES = frozenset({"package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml"})
# Terraform reads a directory as one module, so a file linked into two
# directories really is part of both.
_LINKED_IN_PLACE = (".tf", ".tfvars", ".hcl")


@dataclass
class IndexStats:
    files_scanned: int = 0
    files_indexed: int = 0
    files_skipped: int = 0
    files_pruned: int = 0
    files_failed: int = 0
    files_too_large: int = 0
    projects_found: int = 0
    resources_extracted: int = 0
    entities_extracted: int = 0
    edges_created: int = 0
    technologies: set[str] = field(default_factory=set)
    extractor_hits: dict[str, int] = field(default_factory=dict)
    # Things the user should know about, in plain words.
    warnings: list[str] = field(default_factory=list)

    def warn(self, message: str) -> None:
        logger.info(message)        # the caller shows `warnings`
        self.warnings.append(message)

    def as_dict(self) -> dict:
        return {
            "files_scanned": self.files_scanned,
            "files_indexed": self.files_indexed,
            "files_skipped": self.files_skipped,
            "files_pruned": self.files_pruned,
            "files_failed": self.files_failed,
            "files_too_large": self.files_too_large,
            "projects_found": self.projects_found,
            "resources_extracted": self.resources_extracted,
            "entities_extracted": self.entities_extracted,
            "edges_created": self.edges_created,
            "technologies": sorted(self.technologies),
            "extractor_hits": dict(self.extractor_hits),
            "warnings": list(self.warnings),
        }


def index_paths(
    conn: sqlite3.Connection,
    config: "Config",
    *,
    paths: list[Path] | None = None,
    force: bool = False,
) -> IndexStats:
    """Index one or more paths into the graph."""
    stats = IndexStats()
    targets = paths or config.watch_paths
    if not targets:
        logger.warning("No paths to index; configure watch_paths or pass --path.")
        return stats
    clear_chart_cache()
    try:
        crawl = _Crawl(conn, config, stats, force)
        crawl.run(_canonical_roots(targets, stats))
        stats.edges_created = link(conn).edges_added
    finally:
        clear_chart_cache()
    return stats


# ---------------------------------------------------------------------------
# Roots.
# ---------------------------------------------------------------------------

def _canonical_roots(paths: list[Path], stats: IndexStats) -> list[str]:
    """Absolute, symlink-free, distinct roots, outermost first."""
    roots = set()
    for path in paths:
        root = _true_case(os.path.realpath(path))
        if not os.path.exists(root):
            stats.warn(f"Path does not exist: {path}")
        elif not os.path.isdir(root):
            stats.warn(f"Not a directory: {path}")
        else:
            roots.add(root)
    return sorted(roots)


def _true_case(path: str) -> str:
    """The spelling the filesystem uses. On macOS and Windows ~/Infra and ~/infra
    are one directory, and must not be indexed as two."""
    head, tail = os.path.split(path)
    if not tail:
        return path
    head = _true_case(head)
    try:
        names = os.listdir(head)
    except OSError:
        return os.path.join(head, tail)
    if tail not in names:
        tail = next((n for n in names if n.lower() == tail.lower()), tail)
    return os.path.join(head, tail)


# ---------------------------------------------------------------------------
# One indexing run.
# ---------------------------------------------------------------------------

@dataclass
class _Known:
    """What the database already has about a file."""
    content_hash: str
    project: str
    root: str
    repo: str
    risk_tier: str
    has_facts: bool


@dataclass
class _Pending:
    """An extracted file waiting for its batch to be written."""
    row: FileRow
    root: str
    repo: str
    extraction: ExtractionResult


class _Crawl:
    def __init__(self, conn: sqlite3.Connection, config: "Config", stats: IndexStats,
                 force: bool) -> None:
        self.conn = conn
        self.config = config
        self.stats = stats
        self.force = force
        self.seen: set[str] = set()             # files that belong in the graph
        self.unreadable: list[str] = []         # their contents are unknown, so keep the rows
        self.visited: set[str] = set()          # directories
        self.projects: dict[str, str] = {}      # directory -> project
        self.repos: dict[str, str] = {}         # directory -> git repository
        self.found_projects: dict[str, str] = {}
        self.too_large: list[str] = []
        self.pending: list[_Pending] = []
        self.pending_rows = 0
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'file_facts'").fetchone():
            conn.execute(FACTS_TABLE)
        self.known = {
            r["path"]: _Known(r["content_hash"], r["project_path"] or "", r["root"] or "",
                              r["repo"] or "", r["risk_tier"], r["root"] is not None)
            for r in conn.execute(
                "SELECT f.path, f.content_hash, f.project_path, f.risk_tier, x.root, x.repo "
                "FROM file f LEFT JOIN file_facts x ON x.path = f.path "
                "WHERE instr(f.path, '://') = 0")
        }

    def run(self, roots: list[str]) -> None:
        links: list[tuple[str, str, str]] = []
        indexed_roots = []
        noted = self._noted_resources()
        for root in roots:
            before = len(self.visited)
            empty = True
            for directory, filenames in self._walk(root):
                empty = empty and not filenames and len(self.visited) == before + 1
                for name in filenames:
                    self._visit(directory, name, root, links)
            if empty and any(is_inside(p, root) for p in self.known) \
                    and not any(is_inside(root, r) for r in indexed_roots):
                self.stats.warn(f"{root} is empty. Keeping what was indexed there before, "
                                "in case a disk is not mounted.")
                self.unreadable.append(root)
            indexed_roots.append(root)
        # A link is only worth following when its target was not indexed itself.
        for path, target, root in links:
            if target not in self.seen:
                self.seen.add(target)
                self._index(path, root)
        self._flush()
        self._prune(indexed_roots)
        self._rehome_notes(noted)
        if self.too_large:
            self.stats.files_too_large = len(self.too_large)
            names = ", ".join(self.too_large[:3]) + (", ..." if len(self.too_large) > 3 else "")
            self.stats.warnings.append(
                f"Skipped {len(self.too_large)} file(s) over max_file_size_kb "
                f"({self.config.max_file_size_kb}): {names}")

    # -- Walking -----------------------------------------------------------

    def _walk(self, root: str) -> Iterator[tuple[str, list[str]]]:
        def failed(exc: OSError) -> None:
            self.unreadable.append(str(exc.filename))
            self.stats.warn(f"Cannot read {exc.filename}: {exc.strerror}. "
                            "Keeping what was indexed there before.")

        for directory, dirnames, filenames in os.walk(root, onerror=failed):
            if directory in self.visited:
                dirnames.clear()        # part of an outer root
                continue
            self.visited.add(directory)
            keep = []
            for name in sorted(dirnames):
                if name.startswith(".") and name not in _VISIBLE_DOTDIRS:
                    continue
                if _matches_any(name, self.config.ignore_globs):
                    continue
                path = os.path.join(directory, name)
                if os.path.islink(path):
                    target = os.path.realpath(path)
                    if os.path.isdir(target) and not is_inside(target, root):
                        self.stats.warn(f"Not following {path}: it links to {target}, outside the "
                                        "indexed path. Index that directory itself to include it.")
                    continue
                keep.append(name)
            dirnames[:] = keep
            self._note_directory(directory, root, {*dirnames, *filenames})
            yield directory, sorted(filenames)

    def _note_directory(self, directory: str, root: str, names: set[str]) -> None:
        """Work out the enclosing repository and project of a directory."""
        parent = os.path.dirname(directory)
        if directory == root:
            self.repos[directory] = _enclosing_repo(directory)
        elif os.path.lexists(os.path.join(directory, ".git")):
            self.repos[directory] = directory
        else:
            self.repos[directory] = self.repos[parent]

        limit = self.repos[directory] or root
        if any(m in names or os.path.lexists(os.path.join(directory, m))
               for m in self.config.project_markers):
            project = directory
        elif directory == root:
            project = _detect_project(directory, limit, self.config.project_markers) or root
        elif self.projects[parent] == root and parent == root:
            project = directory         # a folder of loose files directly below the root
        else:
            project = self.projects[parent]
        self.projects[directory] = project

    def _visit(self, directory: str, name: str, root: str,
               links: list[tuple[str, str, str]]) -> None:
        path = os.path.join(directory, name)
        self.stats.files_scanned += 1
        if _should_skip(name, self.config) or get_extractor(Path(path)) is None:
            self.stats.files_skipped += 1
            return
        if os.path.islink(path):
            target = os.path.realpath(path)
            in_place = name.endswith(_LINKED_IN_PLACE) and os.path.dirname(target) != directory
            if not in_place:
                self.stats.files_skipped += 1
                if os.path.isfile(target):
                    links.append((path, target, root))
                return
        self._index(path, root)

    # -- One file ----------------------------------------------------------

    def _index(self, path: str, root: str) -> None:
        try:
            path.encode("utf-8")
        except UnicodeEncodeError:              # Linux allows any bytes in a name; SQLite does not
            self.stats.files_skipped += 1
            self.stats.warn(f"Skipping {ascii(path)}: its name is not valid UTF-8.")
            return
        try:
            stat = os.stat(path)
            if stat.st_size > self.config.max_file_size_kb * 1024:
                self.stats.files_skipped += 1
                self.too_large.append(path)
                return
            if not os.path.isfile(path):        # a FIFO would block forever
                self.stats.files_skipped += 1
                return
            with open(path, "rb") as f:
                raw = f.read()
        except FileNotFoundError:               # deleted since we listed it
            self.stats.files_skipped += 1
            return
        except OSError as exc:
            self.stats.files_skipped += 1
            self.unreadable.append(path)
            self.stats.warn(f"Cannot read {path}: {exc.strerror}. Keeping what was indexed before.")
            return
        fp = Path(path)
        extractor = get_extractor(fp)
        assert extractor is not None            # checked in _visit
        content = _decode(raw)
        if not content or not extractor.accepts(content):
            self.stats.files_skipped += 1
            return

        self.seen.add(path)
        directory = os.path.dirname(path)
        repo, project = self.repos[directory], self.projects[directory]
        if project not in self.found_projects:
            self.found_projects[project] = _detect_project_type(Path(project))
            self.stats.projects_found += 1

        known = self.known.get(path)
        if known and known.root and is_inside(root, known.root):
            root = known.root                   # the outermost root wins, whatever the order
        digest = content_hash(raw, fp)
        if known and known.has_facts and known.content_hash == digest and not self.force:
            self.stats.files_skipped += 1
            if (known.project, known.root, known.repo) != (project, root, repo):
                self._move(path, project, root, repo)
            return

        try:
            extraction = extractor.extract(fp, content)
        except Exception as exc:
            # Keep the old rows, and try again next time.
            self.stats.files_failed += 1
            self.stats.warn(f"{type(extractor).__name__} failed on {path}: {exc!r}")
            return

        environment = infer_environment_from_path(path, environment_base(root, repo))
        self.pending.append(_Pending(
            row=FileRow(
                path=path, project_path=project, name=fp.name, extension=fp.suffix,
                size_bytes=stat.st_size, content_hash=digest,
                modified_at=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                # The linker has the last word. Until then, keep what was known.
                risk_tier=known.risk_tier if known else tier_for_environment(environment)),
            root=root, repo=repo, extraction=extraction))
        self.pending_rows += len(extraction.resources) + len(extraction.entities)
        name = type(extractor).__name__
        self.stats.extractor_hits[name] = self.stats.extractor_hits.get(name, 0) + 1
        self.stats.files_indexed += 1
        if len(self.pending) >= _BATCH_FILES or self.pending_rows >= _BATCH_ROWS:
            self._flush()

    def _move(self, path: str, project: str, root: str, repo: str) -> None:
        with transaction(self.conn):
            self._write_project(project)
            self.conn.execute("UPDATE file SET project_path = ? WHERE path = ?", (project, path))
            self.conn.execute("UPDATE file_facts SET root = ?, repo = ? WHERE path = ?",
                              (root, repo, path))

    # -- Writing -----------------------------------------------------------

    def _flush(self) -> None:
        if not self.pending:
            return
        prepared = [(p, *_prepare(p.extraction, p.row.path)) for p in self.pending]
        with transaction(self.conn):
            for project in dict.fromkeys(p.row.project_path for p in self.pending):
                self._write_project(project)
            for pending, resources, entities, facts in prepared:
                self._write_file(pending, resources, entities, facts)
        self.pending.clear()
        self.pending_rows = 0

    def _write_project(self, project: str) -> None:
        upsert_project(self.conn, ProjectRow(
            path=project, name=os.path.basename(project) or project,
            project_type=self.found_projects[project]))

    def _write_file(self, pending: _Pending, resources: dict[str, tuple], entities: list[EntityRow],
                    facts: dict[str, Any]) -> None:
        conn, path = self.conn, pending.row.path
        upsert_file(conn, pending.row)

        old = {r[0] for r in conn.execute("SELECT uid FROM resource WHERE file_path = ?", (path,))}
        conn.executemany("DELETE FROM resource WHERE uid = ?",
                         [(uid,) for uid in old - resources.keys()])
        for uid, (kind, name, namespace, signals, properties, snippet) in resources.items():
            if uid in old:
                # Environment, tier and namespace stay until the linker has seen every
                # file: a prod database must not turn green for a moment in between.
                conn.execute("UPDATE resource SET properties = ?, context_snippet = ? WHERE uid = ?",
                             (properties, snippet, uid))
                continue
            environment = best_environment(*signals, (infer_environment_from_path(
                path, environment_base(pending.root, pending.repo)), "path"))[0]
            conn.execute(
                "INSERT INTO resource(uid, file_path, kind, name, namespace, environment, risk_tier, "
                "properties, context_snippet) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (uid, path, kind, name, namespace, environment, tier_for_environment(environment),
                 properties, snippet))
        self._replace_edges("DEFINED_IN", "dst", path, "src", "resource", set(resources))

        uids = {e.uid for e in entities}
        conn.executemany("DELETE FROM entity WHERE uid = ?", [
            (r[0],) for r in conn.execute("SELECT uid FROM entity WHERE file_path = ?", (path,)).fetchall()
            if r[0] not in uids])
        for entity in entities:
            upsert_entity(conn, entity)
        self._replace_edges("CONTAINS", "src", path, "dst", "entity", uids)

        for technology in facts["technologies"]:
            upsert_technology(conn, technology)
            self.stats.technologies.add(technology)
        conn.execute(
            "INSERT INTO file_facts(path, root, repo, facts) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(path) DO UPDATE SET root = excluded.root, repo = excluded.repo, "
            "facts = excluded.facts",
            (path, pending.root, pending.repo, json.dumps(facts, separators=(",", ":"))))
        self.stats.resources_extracted += len(resources)
        self.stats.entities_extracted += len(entities)

    def _replace_edges(self, rel: str, file_end: str, path: str, other_end: str, other_kind: str,
                       wanted: set[str]) -> None:
        """Make the DEFINED_IN or CONTAINS edges of one file exactly `wanted`."""
        have = {r[1]: r[0] for r in self.conn.execute(
            f"SELECT id, {other_end}_id FROM edge WHERE {file_end}_kind = 'file' "
            f"AND {file_end}_id = ? AND rel_type = ?", (path, rel))}
        self.conn.executemany("DELETE FROM edge WHERE id = ?",
                              [(i,) for uid, i in have.items() if uid not in wanted])
        self.conn.executemany(
            f"INSERT INTO edge({file_end}_kind, {file_end}_id, {other_end}_kind, {other_end}_id, "
            "rel_type) VALUES ('file', ?, ?, ?, ?)",
            [(path, other_kind, uid, rel) for uid in sorted(wanted - have.keys())])

    # -- Pruning -----------------------------------------------------------

    def _prune(self, roots: list[str]) -> None:
        gone, replaced = [], []
        for path, known in self.known.items():
            if path in self.seen or any(is_inside(path, u) for u in self.unreadable):
                continue
            if successor := self._successor(path, known, roots):
                replaced.append((path, successor))
            elif os.path.isabs(path) and any(is_inside(path, r) for r in roots):
                # Indexed on its own from a directory this root skips, such as .hidden/.
                if known.root and not any(is_inside(known.root, v) for v in self.visited) \
                        and os.path.isfile(path):
                    continue
                gone.append(path)
        # A project changes type when its Dockerfile goes, though no other file did.
        stored = dict(self.conn.execute("SELECT path, project_type FROM project").fetchall())
        changed = [p for p, kind in self.found_projects.items() if stored.get(p, kind) != kind]
        unused = [p for p in stored if p not in self.found_projects and (
            not os.path.isabs(p) and "://" not in p or any(is_inside(p, r) for r in roots))]
        if not (gone or replaced or changed or unused):
            return
        with transaction(self.conn):
            for old, new in replaced:
                self._carry_over(old, new)
            for path in gone + [old for old, _new in replaced]:
                for end in ("src", "dst"):
                    self.conn.execute(f"DELETE FROM edge WHERE {end}_kind = 'file' AND {end}_id = ?",
                                      (path,))
                delete_file_and_dependents(self.conn, path)
            for project in changed:
                self._write_project(project)
            # Deleting a project deletes its files, so only ones without any may go.
            self.conn.executemany(
                "DELETE FROM project WHERE path = ? AND NOT EXISTS "
                "(SELECT 1 FROM file WHERE project_path = project.path)", [(p,) for p in unused])
        self.stats.files_pruned = len(gone) + len(replaced)

    def _successor(self, path: str, known: _Known, roots: list[str]) -> str:
        """The canonical path of a row that an older version stored as typed:
        `--path .` gave main.tf, `--path /tmp/x` gave /tmp/x/main.tf."""
        if known.has_facts:
            return ""
        candidates = [os.path.realpath(path)]
        if not os.path.isabs(path) and os.path.dirname(path):
            candidates += [os.path.normpath(os.path.join(os.path.dirname(r), path)) for r in roots]
        return next((c for c in candidates if c != path and c in self.seen), "")

    def _same_identity(self, kind: str, name: str, namespace: str) -> set[str]:
        return {r[0] for r in self.conn.execute(
            "SELECT uid FROM resource WHERE kind = ? AND name = ? AND namespace = ?",
            (kind, name, namespace))}

    def _noted_resources(self) -> list[tuple[str, tuple[str, str, str], set[str]]]:
        """Resources with `engram annotate` notes, and everything else that shares their name."""
        rows = self.conn.execute(
            "SELECT DISTINCT r.uid, r.kind, r.name, r.namespace FROM annotation_user a "
            "JOIN resource r ON r.uid = a.target_uid").fetchall()
        return [(r[0], (r[1], r[2], r[3]), self._same_identity(r[1], r[2], r[3])) for r in rows]

    def _rehome_notes(self, noted: list[tuple[str, tuple[str, str, str], set[str]]]) -> None:
        """A uid contains the file path, so moving a file would lose the notes on what it declares.
        Hand them to the resource of the same kind, name and namespace that just appeared."""
        for uid, identity, before in noted:
            now = self._same_identity(*identity)
            appeared = now - before
            if uid in now or len(appeared) != 1:
                continue
            with transaction(self.conn):
                self.conn.execute("UPDATE OR IGNORE annotation_user SET target_uid = ? "
                                  "WHERE target_uid = ?", (*appeared, uid))

    def _carry_over(self, old: str, new: str) -> None:
        """Move what the user said about a resource to its new uid."""
        for r in self.conn.execute(
                "SELECT uid, kind, name, namespace FROM resource WHERE file_path = ?", (old,)).fetchall():
            uid = resource_uid(r["kind"], r["name"], r["namespace"], new)
            if self.conn.execute("SELECT 1 FROM resource WHERE uid = ?", (uid,)).fetchone():
                for table, column in (("annotation_user", "target_uid"),
                                      ("resource_service", "resource_uid")):
                    self.conn.execute(f"UPDATE OR IGNORE {table} SET {column} = ? WHERE {column} = ?",
                                      (uid, r["uid"]))


# ---------------------------------------------------------------------------
# From an extraction to rows and facts. Everything is redacted here, once.
# ---------------------------------------------------------------------------

def _prepare(extraction: ExtractionResult, path: str) -> tuple[dict[str, tuple], list[EntityRow], dict]:
    resources: dict[str, tuple] = {}
    facts: dict[str, Any] = {"resources": {}, "edges": [], "refs": [], "file": extraction.link}
    by_name: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for res in extraction.resources:
        uid = resource_uid(res.kind, res.name, res.namespace, path)
        if uid in resources:
            continue
        signals = [(res.environment, res.environment_source or "tag")] if res.environment else []
        resources[uid] = (res.kind, res.name, res.namespace, signals,
                          json.dumps(_clean(res.properties)), redact_text(res.context_snippet))
        facts["resources"][uid] = {"namespace": res.namespace, "signals": signals, **res.link}
        for kind in (res.kind, ""):
            by_name.setdefault((kind, res.name), []).append((uid, res.namespace))

    entities: dict[str, EntityRow] = {}
    owners: dict[tuple[str, str], str] = {}
    entity_uids: dict[tuple[str, str, str], str] = {}
    for ent in extraction.entities:
        # Two containers may both set DATABASE_URL, to different things.
        first = owners.setdefault((ent.name, ent.entity_type), ent.owner)
        uid = entity_uid(ent.name if ent.owner == first else f"{ent.name}|{ent.owner}",
                         ent.entity_type, path)
        entity_uids[(ent.name, ent.entity_type, ent.owner)] = uid
        entities[uid] = EntityRow(
            uid=uid, file_path=path, name=ent.name, entity_type=ent.entity_type,
            value=redact_value(ent.name, ent.value), context_snippet=redact_text(ent.context_snippet))

    technologies = [t.strip().lower() for t in extraction.technologies]
    for edge in extraction.edges:
        if edge.source_kind == "file":
            sources = [path]
        else:
            sources = [uid for uid, namespace in by_name.get((edge.source_type, edge.source_name), ())
                       if namespace == edge.source_namespace]
        props = _clean(edge.properties)
        for source in sources:
            if edge.target_kind in ("resource", "file"):
                facts["refs"].append([source, edge.target_kind, edge.target_type, edge.target_name,
                                      edge.target_namespace, edge.scope, edge.rel_type, props,
                                      edge.fallback])
                continue
            target: str | None = edge.target_name
            if edge.target_kind == "technology":
                target = edge.target_name.strip().lower()
                technologies.append(target)
            elif edge.target_kind == "entity":
                target = entity_uids.get((edge.target_name, edge.target_type, edge.target_namespace))
            if target:
                facts["edges"].append([edge.source_kind, source, edge.target_kind, target,
                                       edge.rel_type, props])
    facts["technologies"] = sorted({t for t in technologies if t})
    return resources, list(entities.values()), facts


def _clean(properties: dict[str, Any]) -> dict[str, Any]:
    """Redacted and JSON-safe. The budget stops YAML aliases that expand forever."""
    budget = _MAX_PROPERTY_NODES

    def clean(value: Any, name: str) -> Any:
        nonlocal budget
        budget -= 1
        if budget < 0:
            return None
        if isinstance(value, str):
            return redact_value(name, value)
        if isinstance(value, dict):
            label = value.get("name")
            return {str(k): clean(v, label if k == "value" and isinstance(label, str) else str(k))
                    for k, v in value.items()}
        if isinstance(value, (list, tuple, set)):
            return [clean(v, name) for v in value]
        if value is None or isinstance(value, (bool, int)):
            return value
        return value if isinstance(value, float) and math.isfinite(value) else str(value)

    return clean(properties, "")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def content_hash(raw: bytes, path: Path) -> str:
    """What `file.content_hash` holds for a file with these bytes.

    A Helm template needs its path: it is rendered with the values and helpers of
    the chart around it, so it has to be read again when those change.
    """
    digest = hashlib.sha256(_INDEX_VERSION + raw)
    if chart := chart_for_template(path):
        digest.update(chart.fingerprint.encode())
    return digest.hexdigest()[:16]


def _decode(raw: bytes) -> str:
    """Text with \\n line ends; '' for an empty or binary file."""
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = raw.decode("utf-16", errors="ignore")
    elif b"\0" in raw[:8192]:
        return ""
    else:
        text = raw.decode("utf-8-sig", errors="ignore")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _matches_any(name: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(name, p) or name == p for p in patterns)


def _should_skip(name: str, config: "Config") -> bool:
    return (os.path.splitext(name)[1].lower() in _BINARY_EXT or name in _LOCK_FILES
            or _matches_any(name, config.ignore_globs))


def _enclosing_repo(directory: str) -> str:
    """The git repository around a directory, or ''. A home directory kept in git
    for its dotfiles does not turn everything below it into one repository."""
    home = os.path.realpath(Path.home())
    while True:
        if directory != home and os.path.lexists(os.path.join(directory, ".git")):
            return directory
        parent = os.path.dirname(directory)
        if parent == directory:
            return ""
        directory = parent


def _detect_project(start: str, limit: str, markers: list[str]) -> str:
    """The nearest directory with a project marker, from start up to limit."""
    while is_inside(start, limit):
        if any(os.path.lexists(os.path.join(start, m)) for m in markers):
            return start
        parent = os.path.dirname(start)
        if parent == start:
            break
        start = parent
    return ""


def _detect_project_type(project_path: Path) -> str:
    markers = {
        "requirements.txt": "python", "pyproject.toml": "python", "setup.py": "python",
        "package.json": "node", "go.mod": "go", "Cargo.toml": "rust",
        "Makefile": "make", "Dockerfile": "docker",
        "docker-compose.yml": "docker-compose", "docker-compose.yaml": "docker-compose",
        "Jenkinsfile": "jenkins", "main.tf": "terraform", "terragrunt.hcl": "terragrunt",
        "Chart.yaml": "helm", "kustomization.yaml": "kustomize",
        "Vagrantfile": "vagrant",
    }
    found = []
    for marker_file, ptype in markers.items():
        if (project_path / marker_file).exists() and ptype not in found:
            found.append(ptype)
    return "+".join(found) if found else "folder"
