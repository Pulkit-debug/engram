"""What a parsed command means, and the argument parsing every handler shares."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from engram.hook.shell import SimpleCommand, basename
from engram.host import local_path

DESTRUCTIVE = "destructive"
MUTATING = "mutating"
READ = "read"


@dataclass
class CommandIntent:
    """Result of parsing a Bash command for blast-radius assessment."""

    # The operation phrase passed to assess(), e.g. "terraform destroy".
    operation: str
    # The first target named by the command (best effort, may be "").
    target: str
    # False means "nothing to do with infrastructure": the hook exits at once.
    is_infra_command: bool
    # Why the classifier picked this target (for debugging / explainer text).
    rationale: str = ""

    op_class: str = ""
    targets: list[str] = field(default_factory=list)
    namespace: str = ""
    cwd: str = ""
    # The command acts on whatever is configured in its directory (terraform, compose).
    directory_scoped: bool = False
    # Files or directories the command names; matched by path, not by name.
    paths: list[str] = field(default_factory=list)
    # Strings that say where this lands: profile, context, project, var file, stack.
    hints: list[str] = field(default_factory=list)
    # Kubernetes context in effect, when the command or its environment names one.
    kube_context: str = ""
    uses_kube: bool = False
    # False when we know something destructive runs but not exactly where, as with
    # `make destroy`. That is worth a question, never a hard block.
    precise: bool = True
    # Daily work in Docker on this machine: `docker compose down` without -v, removing an image,
    # resetting a test database in a container. Not worth a question outside production and staging.
    routine: bool = False


def _none(why: str) -> CommandIntent:
    return CommandIntent("", "", False, why)


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

@dataclass
class _Args:
    positional: list[str]
    flags: dict[str, list[str]]

    def has(self, *names: str) -> bool:
        return any(n in self.flags for n in names)

    def get(self, *names: str) -> list[str]:
        return [v for n in names for v in self.flags.get(n, []) if v]

    def first(self, *names: str) -> str:
        values = self.get(*names)
        return values[0] if values else ""


def _parse_args(args: list[str], valued: frozenset[str] = frozenset(), *,
                greedy: frozenset[str] = frozenset(), all_valued: bool = False) -> _Args:
    """Split args into positionals and flags.

    valued:     flags whose value is the next word.
    greedy:     flags that take every following non-flag word (aws --instance-ids a b).
    all_valued: once past `<service> <action>`, an unknown long flag takes a value.
    """
    positional: list[str] = []
    flags: dict[str, list[str]] = {}
    i = 0
    while i < len(args):
        tok = args[i]
        i += 1
        if tok == "--":
            positional += args[i:]
            break
        if not tok.startswith("-") or tok == "-":
            positional.append(tok)
            continue
        if "=" in tok:
            name, _, value = tok.partition("=")
            flags.setdefault(name, []).append(value)
            continue
        values = flags.setdefault(tok, [])
        if tok in greedy:
            while i < len(args) and not args[i].startswith("-"):
                values.append(args[i])
                i += 1
        elif tok in valued or (all_valued and len(positional) >= 2 and tok.startswith("--")
                               and i < len(args) and not args[i].startswith("-")):
            if i < len(args):
                values.append(args[i])
                i += 1
        elif len(tok) > 2 and tok[1] != "-" and tok[:2] in valued:
            flags.setdefault(tok[:2], []).append(tok[2:])    # -nprod
    return _Args(positional, flags)


def _is_dry_run(a: _Args) -> bool:
    for name in ("--dry-run", "--dryrun", "--what-if", "--no-execute-changeset"):
        if name in a.flags and a.first(name).lower() not in ("none", "false"):
            return True
    return False


def _paths(cmd: SimpleCommand, names: list[str]) -> list[str]:
    """Resolve file arguments against the command's directory."""
    out = []
    for name in names:
        if not name or name == "-" or "://" in name or "$" in name:
            continue
        p = local_path(name)
        if not os.path.isabs(p) and cmd.cwd:
            p = os.path.join(cmd.cwd, p)
        out.append(os.path.normpath(p))
    return out


def _inner_destructive(argv: list[str]) -> str:
    """The destructive command run inside a container, if there is one."""
    if not argv:
        return ""
    if basename(argv[0]) in ("sh", "bash", "ash") and len(argv) > 2:
        text = argv[-1]
    else:
        text = " ".join(argv)
    m = re.search(r"\brm\s+-\w*[rRf]\w*|\bdrop\s+(?:database|table|schema)\b|\btruncate\s+table\b"
                  r"|\bflushall\b|\bflushdb\b|\bdropDatabase\b|\bdropdb\b|\bmkfs\b", text, re.I)
    return m[0] if m else ""
