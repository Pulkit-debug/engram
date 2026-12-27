"""The same answers the MCP tools give, laid out for a person at a terminal."""

from __future__ import annotations

import os
from collections import Counter
from pathlib import Path
from typing import Any

from engram.ui import count, say

_COLOR = {"production": "bold red", "staging": "yellow"}


def short(path: str) -> str:
    """A path as a person would write it: relative to here, or from ~."""
    if not path:
        return ""
    for base, prefix in ((Path.cwd(), ""), (Path.home(), "~" + os.sep)):
        try:
            rest = Path(path).relative_to(base)
        except ValueError:
            continue
        return f"{prefix}{rest}" if rest.parts else (prefix.rstrip(os.sep) or ".")
    return path


def _title(text: str, note: str = "") -> None:
    say()
    say((text, "bold"), f"  {note}" if note else "")


def _node(n: dict[str, Any], extra: str = "") -> None:
    env = n.get("environment") or ""
    say(f"  {n.get('kind', '')} ", (n.get("name") or n.get("label") or "", "bold"),
        ("  " + env, _COLOR.get(env, "dim")) if env else "", (f"  {extra}", "dim") if extra else "",
        (f"  {short(n.get('file', ''))}", "dim"))


def _not_found(answer: dict[str, Any]) -> bool:
    if answer.get("found"):
        return False
    say(answer.get("message") or answer.get("error") or "Nothing found.")
    if answer.get("closest"):
        say("Did you mean: ", (", ".join(answer["closest"]), "bold"))
    return True


def _limited(nodes: list[dict[str, Any]], show, limit: int = 25) -> None:
    for n in nodes[:limit]:
        show(n)
    if len(nodes) > limit:
        say(f"  and {len(nodes) - limit} more (--json shows all)")


def dependents(answer: dict[str, Any]) -> None:
    if _not_found(answer):
        return
    say((answer["target"], "bold"), f" matches {count(len(answer['matched']), 'thing')}:")
    _limited(answer["matched"], _node, 10)
    found = answer.get("dependents") or []
    total = answer.get("dependent_count", len(found))
    if not found:
        _title("Nothing indexed depends on it.")
        return
    _title(f"{count(total, 'thing')} depend{'s' if total == 1 else ''} on it:")
    _limited(found, lambda n: _node(n, f"via {n['via']}" if n.get("via") else ""))


def context(answer: dict[str, Any]) -> None:
    if _not_found(answer):
        return
    envs = ", ".join(answer["summary"].get("environments") or []) or "environment unknown"
    say((answer["target"], "bold"), "  ", (envs, _COLOR.get(envs, "dim")))
    if answer.get("resources"):
        _title("What it is")
        _limited(answer["resources"], _node, 12)
    needs = [n for n in answer.get("dependencies") or [] if n.get("kind") != "technology"]
    if needs:
        _title("What it needs")
        _limited(needs, _node, 12)
    needed_by = answer.get("dependents") or []
    if needed_by:
        _title("What depends on it")
        _limited(needed_by, _node, 12)
    env = answer.get("env_vars") or {}
    names = sorted({v["name"] for key in ("defined", "referenced") for v in env.get(key) or []})
    if names:
        _title("Environment variables", "engram env NAME shows where each is set")
        say("  " + ", ".join(names))
    tech = sorted({n["name"] for n in answer.get("dependencies") or [] if n.get("kind") == "technology"})
    if tech:
        _title("Uses")
        say("  " + ", ".join(tech))
    for memory in answer.get("memories") or []:
        say("  Remembered: ", str(memory.get("content", "")))


def env_var(answer: dict[str, Any]) -> None:
    if _not_found(answer):
        return
    say((answer["var_name"], "bold"))
    for key, title in (("defined_in", "Set in"), ("referenced_in", "Used by")):
        rows = answer.get(key) or []
        _title(f"{title} {count(len(rows), 'file')}" if rows else f"{title} no indexed file")
        _limited(rows, lambda r: say("  ", short(r["file"]),
                                     (f"  = {r['value']}", "dim") if r.get("value") else ""))


_FORMATS = {"tf": "Terraform", "k8s": "Kubernetes", "kube": "Kubernetes", "helm": "Helm",
            "compose": "Compose", "docker": "Docker", "jenkins": "Jenkins", "gha": "GitHub Actions",
            "cfn": "CloudFormation", "aws": "live AWS", "gcp": "live Google Cloud",
            "azure": "live Azure", "make": "Make", "shell": "scripts", "kustomize": "Kustomize",
            "terragrunt": "Terragrunt", "ansible": "Ansible"}


def graph_summary(conn: Any) -> list[tuple[str, str]]:
    """What the index holds, as (label, value) lines."""
    projects, files = (conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                       for t in ("project", "file"))
    kinds: Counter[str] = Counter()
    envs: Counter[str] = Counter()
    for kind, env in conn.execute("SELECT kind, environment FROM resource"):
        prefix = kind.split(":", 1)[0]
        kinds[_FORMATS.get(prefix, prefix)] += 1
        envs[env or ""] += 1
    total = sum(kinds.values())
    links = conn.execute("SELECT count(*) FROM edge").fetchone()[0]
    lines = [("Repos", f"{projects:,}  ({count(files, 'file')})"),
             ("Resources", f"{total:,}" + (
                 "  (" + ", ".join(f"{name} {n:,}" for name, n in kinds.most_common(6)) + ")"
                 if total else "")),
             ("Production", f"{envs['production']:,} of them" if total else "0"),
             ("Links", f"{links:,}  (what depends on what)")]
    memories = conn.execute("SELECT count(*) FROM memory").fetchone()[0]
    return [*lines, ("Memories", f"{memories:,}")] if memories else lines
