"""What the four importers share: running a provider's CLI, and storing its answer.

An importer is a table of `Listing`s. Each one runs a command or two and yields
`CloudResource`s. `Importer.run` stores the result of a listing in one short
transaction, after the CLI has finished, and drops what the provider no longer
reports. A listing that failed drops nothing.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Iterator

from engram.db import redact_properties, transaction
from engram.extractors.base import environment_from_tags, image_name
from engram.graph import (
    EdgeSpec,
    FileRow,
    ResourceRow,
    resource_uid,
    upsert_edge,
    upsert_file,
    upsert_resource,
    upsert_technology,
)
from engram.redact import redact_text
from engram.safety.blast_radius import infer_environment_from_path, tier_for_environment

CLI_TIMEOUT_S = 120.0
_RETRY_DELAYS_S = (1.0, 4.0)

# A virtual file row whose content_hash starts with this records a completed scan
# and the resource kinds it covered, so drift knows "none" from "never looked".
SCANNED = "scanned "

_CLI_ENV = {
    "AWS_PAGER": "", "AWS_CLI_AUTO_PROMPT": "off",
    "AZURE_EXTENSION_USE_DYNAMIC_INSTALL": "no", "AZURE_CORE_NO_COLOR": "1",
    "CLOUDSDK_CORE_DISABLE_PROMPTS": "1", "PYTHONIOENCODING": "utf-8",
}
_THROTTLED = re.compile(r"(?i)throttl|too ?many ?requests|RequestLimitExceeded|rate ?(limit )?exceeded"
                        r"|SlowDown|RESOURCE_EXHAUSTED|\b429\b")
# Every other command would fail the same way, so the import stops.
_NO_SESSION = re.compile(
    r"(?i)ExpiredToken|token has expired|session .{0,40}expired|unable to locate credentials"
    r"|config profile .* could not be found|gcloud auth (application-default )?login"
    r"|do(es)? not currently have an active account|reauthentication|invalid_grant"
    r"|az login|AADSTS\d+|subscription of .* doesn't exist"
    r"|you must be logged in|unable to connect to the server|connection to the server .* was refused"
    r"|context .* does not exist|getting credentials")
_ERROR_LINE = re.compile(r"(?i)^\s*(error\b|an error occurred|fatal\b|unable to|bigquery error)")


class CliError(Exception):
    """A provider CLI could not answer. The message is safe to show."""


class SessionError(CliError):
    """Nobody is logged in, or nothing answers: no other command can work either."""


@dataclass
class CloudImportStats:
    discovered: int = 0
    inserted: int = 0
    removed: int = 0
    per_kind: dict[str, int] = field(default_factory=dict)
    errors: list[tuple[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    scope: str = ""                    # where this looked, in words

    @property
    def succeeded(self) -> bool:
        """At least one kind was listed, even if the list was empty."""
        return bool(self.per_kind)


@dataclass
class CloudResource:
    kind: str
    name: str
    location: str = ""                 # region, zone or namespace; the importer's own if empty
    key: str = ""                      # the provider's unique id, where names repeat
    ids: dict[str, Any] = field(default_factory=dict)    # identifiers and addresses, stored as is
    props: dict[str, Any] = field(default_factory=dict)  # everything else, stored redacted
    tags: Any = None
    uses: dict[str, Any] = field(default_factory=dict)   # ids of what it cannot run without
    fallback_env: str = ""             # the parent's environment, if this one has none
    managed_by: str = ""               # the tool that says it manages this, if tags do not tell
    auto_created: bool = False         # made by the provider, not by a person
    images: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Listing:
    kinds: tuple[str, ...]             # every resource kind this listing accounts for
    load: Callable[[Any], Iterable[CloudResource]]
    everywhere: bool = False           # a service without regions


# ---------------------------------------------------------------------------
# Running a CLI.
# ---------------------------------------------------------------------------

def find_cli(name: str, message: str) -> str:
    # The full path: on Windows these are .cmd shims, which Popen does not find by name.
    path = shutil.which(name)
    if not path:
        raise SessionError(message)
    return path


def check_argument(value: str, what: str, cli: str = "") -> str:
    """Refuse a value that the CLI or a Windows shell would read as something else."""
    bad = value.startswith("-") or "://" in value or any(ord(c) < 32 for c in value)
    # cmd.exe runs .cmd shims and expands these even inside quotes.
    if bad or (cli.lower().endswith((".cmd", ".bat")) and re.search(r'[&|<>^%!"]', value)):
        raise CliError(f"{what} {value!r} is not a valid name.")
    return value


@dataclass
class Completed:
    returncode: int
    stdout: str
    stderr: str


def run_process(argv: list[str], timeout: float = CLI_TIMEOUT_S) -> Completed:
    """Run a CLI without a terminal, and take its children down with it on timeout."""
    own_group: dict[str, Any] = (
        {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
        if os.name == "nt" else {"start_new_session": True})
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env={**os.environ, **_CLI_ENV}, **own_group)
    try:
        out, err = proc.communicate(timeout=timeout)
    except BaseException:              # a timeout, or Ctrl+C
        _kill_tree(proc)
        proc.communicate()
        raise
    return Completed(proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"))


def _kill_tree(proc: subprocess.Popen) -> None:
    # gcloud and the .cmd shims start the real program as a child.
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       capture_output=True, check=False)
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def run_cli(argv: list[str], what: str) -> str:
    """The command's stdout. Retries throttling; raises CliError with the CLI's own words."""
    for delay in (*_RETRY_DELAYS_S, None):
        try:
            result = run_process(argv, timeout=CLI_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise CliError(f"{what}: no answer after {CLI_TIMEOUT_S:.0f}s.") from None
        except OSError as exc:
            raise CliError(f"{what}: cannot run {argv[0]}: {exc.strerror or exc}.") from exc
        if result.returncode == 0:
            return result.stdout
        output = result.stderr.strip() or result.stdout.strip()
        if delay is None or not _THROTTLED.search(output):
            break
        time.sleep(delay)
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    reason = next((line for line in lines if _ERROR_LINE.match(line)), lines[-1] if lines else
                  f"exit code {result.returncode} and no message")
    message = f"{what}: {redact_text(reason)[:400]}"
    raise (SessionError if _NO_SESSION.search(output) else CliError)(message)


def parse_json(text: str, what: str) -> Any:
    """Parse a CLI's output, skipping any notice printed around the JSON. None if empty."""
    text = text.lstrip("\ufeff").strip()
    if not text:
        return None
    for start in re.finditer(r"^[\[{]", text, re.MULTILINE):
        try:
            data = json.JSONDecoder().raw_decode(text, start.start())[0]
            if "\\ud" in text.lower():     # half an emoji, which SQLite cannot store
                data = json.loads(json.dumps(data, ensure_ascii=False).encode("utf-8", "replace"))
            return data
        except ValueError:
            continue
    first = redact_text(text.splitlines()[0])[:80]
    raise CliError(f"{what}: expected JSON, got {first!r}.")


# ---------------------------------------------------------------------------
# Reading answers.
# ---------------------------------------------------------------------------

def dig(data: Any, path: str, default: Any = "") -> Any:
    """`dig(db, "Endpoint.Address")`. Missing and null both give the default."""
    for part in path.split("."):
        data = data.get(part) if isinstance(data, dict) else None
    return default if data is None else data


def rows(data: Any, path: str = "") -> list[dict]:
    """The list of objects at `path`."""
    found = dig(data, path, []) if path else data
    return [r for r in found if isinstance(r, dict)] if isinstance(found, list) else []


def pick(data: dict, **paths: str) -> dict[str, Any]:
    """`pick(db, engine="Engine")` -> {"engine": db["Engine"]}."""
    return {name: dig(data, path) for name, path in paths.items()}


def last_part(path: Any) -> str:
    return str(path or "").rstrip("/").rsplit("/", 1)[-1]


def tag_map(tags: Any) -> dict[str, str]:
    """AWS writes tags as [{"Key": k, "Value": v}], or as a plain map like the others."""
    if isinstance(tags, dict):
        return {str(k): str(v) for k, v in tags.items() if v is not None}
    out = {}
    for tag in rows(tags):
        key = tag.get("Key") or tag.get("TagKey") or tag.get("key")
        value = tag.get("Value") or tag.get("TagValue") or tag.get("value") or ""
        if key:
            out[str(key)] = str(value)
    return out


def environment_for(tags: dict[str, str], name: str, fallback: str = "") -> str:
    """The environment of a cloud resource. A tag that names one beats the resource's
    name; a tag with an unknown value ("shared") is only used when nothing else is known."""
    # acme:environment, EnvironmentName and env_name are the same tag to a person.
    keys = {re.sub(r"(?i)[_-]?name$", "", k.rsplit(":", 1)[-1]) or k: v for k, v in tags.items()}
    tagged, source = environment_from_tags(keys)
    if source == "tag":
        return tagged
    return infer_environment_from_path(name) or _run_together(name) or fallback or tagged


def _run_together(name: str) -> str:
    """Storage accounts cannot contain dashes: stacmeprodfiles, acmedev."""
    for word in re.split(r"[^a-z0-9]+", name.lower()):
        if re.search(r"(?<!non)(?<!pre)prod(?!uc|ig)|production", word):
            return "production"
        if "staging" in word or "preprod" in word:
            return "staging"
        if word.endswith("dev") or "nonprod" in word:
            return "dev"
    return ""


def manager_from_tags(tags: dict[str, str]) -> str:
    """Which tool says it manages this resource."""
    if stack := tags.get("aws:cloudformation:stack-name"):
        return f"CloudFormation stack {stack}"
    for key, value in tags.items():
        word = re.sub(r"[^a-z]", "", key.rsplit("/", 1)[-1].lower())
        if word in ("managedby", "createdby", "provisioner", "provisionedby") and value:
            if re.search(r"(?i)terraform|tofu|pulumi|cloudformation|cdk|helm|argo|flux|crossplane|"
                         r"ansible|bicep|terragrunt", value):
                return value
        if word == "terraform" and value.lower() not in ("false", "no", "0", ""):
            return "Terraform"
    return ""


# ---------------------------------------------------------------------------
# Importing.
# ---------------------------------------------------------------------------

class Importer:
    """One run against one account, project, subscription or cluster."""

    source = ""                        # value of properties.discovered_from
    technology = ""
    tags_key = "tags"                  # what this provider calls them
    location = ""                      # where a resource is unless it says otherwise

    def __init__(self, conn: sqlite3.Connection, stats: CloudImportStats) -> None:
        self.conn = conn
        self.stats = stats
        self.problems: list[str] = []  # what went wrong inside the current listing
        self._answers: dict[tuple[str, ...], Any] = {}

    # Each provider says where its rows live.
    def file_path(self, service: str, resource: CloudResource) -> str:
        raise NotImplementedError

    def scan_path(self, service: str, listing: Listing) -> str:
        raise NotImplementedError

    def covers(self, service: str, listing: Listing, file_path: str, location: str) -> bool:
        """Would this listing have returned a row stored at `file_path`?"""
        raise NotImplementedError

    def scope(self, resource: CloudResource) -> dict[str, str]:
        """Provenance stored on every resource."""
        raise NotImplementedError

    def file_name(self, service: str, path: str) -> str:
        return f"{path.split(':', 1)[0]}:{service}"

    def json(self, argv: list[str], what: str) -> Any:
        """Run a command and parse it. Asking twice in one run costs one call."""
        key = tuple(argv)
        if key not in self._answers:
            self._answers[key] = parse_json(run_cli(argv, what), what)
        return self._answers[key]

    @contextmanager
    def guard(self) -> Iterator[None]:
        """Let one bad item or one denied sub-call fail without losing the others."""
        try:
            yield
        except SessionError:
            raise
        except CliError as exc:
            self.problems.append(str(exc))
        except (KeyError, IndexError, TypeError, AttributeError, ValueError) as exc:
            self.problems.append(f"skipped an item with an unexpected shape ({exc!r})")

    def each(self, items: Iterable[Any], build: Callable[[Any], CloudResource | None],
             ) -> Iterator[CloudResource]:
        for item in items:
            built = None
            with self.guard():
                built = build(item)
                if built is not None and not built.name:
                    built = None
                    raise ValueError("it has no name")
            if built is not None:
                yield built

    def warn(self, message: str) -> None:
        if message not in self.stats.warnings:
            self.stats.warnings.append(message)

    def run(self, services: dict[str, tuple[Listing, ...]], kinds: Iterable[str]) -> None:
        wanted = list(dict.fromkeys(kinds))
        for i, service in enumerate(wanted):
            if service not in services:
                self.stats.errors.append((service, unknown_kind(service, services)))
                continue
            try:
                for listing in services[service]:
                    self._run_listing(service, listing)
            except SessionError as exc:
                skipped = f" Not tried: {', '.join(wanted[i + 1:])}." if wanted[i + 1:] else ""
                self.stats.errors.append((service, f"{exc}{skipped}"))
                break
        from engram.inference.cloud_attachments import link_cloud_attachments
        if self.stats.succeeded:
            link_cloud_attachments(self.conn)

    def _run_listing(self, service: str, listing: Listing) -> None:
        self.problems = []
        try:
            resources = list(listing.load(self))
        except SessionError:
            raise
        except CliError as exc:
            self.stats.errors.append((service, str(exc)))
            return
        self.stats.errors += [(service, p) for p in dict.fromkeys(self.problems)]
        complete = not self.problems
        if resources or complete:
            stored, removed = self._store(service, listing, resources, complete)
            self.stats.per_kind[service] = self.stats.per_kind.get(service, 0) + stored
            self.stats.discovered += stored
            self.stats.inserted += stored
            self.stats.removed += removed

    # -- Storing ---------------------------------------------------------

    def _store(self, service: str, listing: Listing, resources: list[CloudResource],
               complete: bool) -> tuple[int, int]:
        built = {}
        for resource in resources:
            resource.location = resource.location or (
                "global" if listing.everywhere else self.location)
            row = self._row(service, resource)
            built[row.uid] = (row, resource)
        with transaction(self.conn) as conn:
            upsert_technology(conn, self.technology, "cloud")
            self._store_files(conn, service, listing, [row for row, _ in built.values()], complete)
            for row, resource in built.values():
                upsert_resource(conn, row)
                _link_technologies(conn, row.uid, self.technology, resource.images)
            removed = self._sweep(conn, service, listing, {u: r for u, (r, _) in built.items()},
                                  complete)
        return len(built), removed

    def _row(self, service: str, resource: CloudResource) -> ResourceRow:
        tags = tag_map(resource.tags)
        env = environment_for(tags, resource.name, resource.fallback_env)
        path = self.file_path(service, resource)
        properties = {
            **redact_properties(resource.props), **resource.ids,
            "native_id": resource.key, self.tags_key: redact_properties(tags),
            "managed_by": resource.managed_by or manager_from_tags(tags),
            "auto_created": resource.auto_created or None,
            "_attachments": {k: v for k, v in resource.uses.items() if v},
            "discovered_from": self.source, **self.scope(resource),
        }
        return ResourceRow(
            uid=resource_uid(resource.kind, resource.key or resource.name, resource.location, path),
            file_path=path, kind=resource.kind, name=resource.name, namespace=resource.location,
            environment=env, risk_tier=tier_for_environment(env),
            properties={k: v for k, v in properties.items() if v not in (None, "", [], {})},
            context_snippet=f"discovered in {path.split('://', 1)[1]} via {self.source}",
        )

    def _store_files(self, conn: sqlite3.Connection, service: str, listing: Listing,
                     built: list[ResourceRow], complete: bool) -> None:
        tiers: dict[str, set[str]] = {}
        for row in built:
            tiers.setdefault(row.file_path, set()).add(row.risk_tier)
        scan_path = self.scan_path(service, listing)
        if complete:
            tiers.setdefault(scan_path, set())
        for path, found in tiers.items():
            old = conn.execute("SELECT content_hash, risk_tier FROM file WHERE path = ?",
                               (path,)).fetchone()
            scanned = set(scanned_kinds(old["content_hash"])) if old else set()
            if complete and path == scan_path:
                scanned |= set(listing.kinds)
            if old and scanned - set(listing.kinds):     # other listings share this path
                found.add(old["risk_tier"])
            upsert_file(conn, FileRow(
                path=path, project_path="", name=self.file_name(service, path),
                content_hash=SCANNED + " ".join(sorted(scanned)) if scanned else "",
                modified_at=datetime.now(timezone.utc).isoformat(),
                risk_tier=next((t for t in ("red", "orange") if t in found), "green"),
            ))

    def _sweep(self, conn: sqlite3.Connection, service: str, listing: Listing,
               stored: dict[str, ResourceRow], complete: bool) -> int:
        """Delete rows the provider no longer reports, and older copies of ones it does."""
        by_name: dict[tuple[str, str], list[str]] = {}
        for uid, row in stored.items():
            by_name.setdefault((row.kind, row.name), []).append(uid)
        marks = ",".join("?" * len(listing.kinds))
        removed = 0
        for old in conn.execute(
                f"SELECT uid, kind, name, namespace, file_path FROM resource WHERE kind IN ({marks})",
                listing.kinds).fetchall():
            if old["uid"] in stored or not self.covers(service, listing, old["file_path"],
                                                       old["namespace"]):
                continue
            successors = by_name.get((old["kind"], old["name"]), [])
            # Rows from before ids were part of the uid, or stored under another path.
            outdated = bool(successors) and old["uid"] == resource_uid(
                old["kind"], old["name"], old["namespace"], old["file_path"])
            if not complete and not outdated:
                continue
            if outdated or len(successors) == 1:
                for uid in successors:           # what the user said about it still holds
                    conn.execute(
                        "INSERT OR IGNORE INTO annotation_user(target_uid, key, value, set_by, set_at) "
                        "SELECT ?, key, value, set_by, set_at FROM annotation_user "
                        "WHERE target_uid = ?", (uid, old["uid"]))
                conn.execute("DELETE FROM annotation_user WHERE target_uid = ?", (old["uid"],))
            removed += not outdated
            delete_resource(conn, old["uid"])
        return removed


def unknown_kind(kind: str, known: Iterable[str]) -> str:
    close = difflib.get_close_matches(kind, list(known), n=1, cutoff=0.7)
    hint = f" Did you mean '{close[0]}'?" if close else ""
    return f"unknown kind.{hint} Supported: {', '.join(sorted(known))}."


def scanned_kinds(content_hash: str | None) -> list[str]:
    return (content_hash or "")[len(SCANNED):].split() \
        if (content_hash or "").startswith(SCANNED) else []


def delete_resource(conn: sqlite3.Connection, uid: str) -> None:
    conn.execute("DELETE FROM edge WHERE (src_kind = 'resource' AND src_id = ?) "
                 "OR (dst_kind = 'resource' AND dst_id = ?)", (uid, uid))
    conn.execute("DELETE FROM resource WHERE uid = ?", (uid,))


def _link_technologies(conn: sqlite3.Connection, uid: str, provider: str,
                       images: list[str]) -> None:
    wanted: dict[str, dict[str, str]] = {provider: {}}
    for image in images:
        if tech := image_name(image):
            wanted[tech] = {"image_ref": redact_text(image)}
            conn.execute("INSERT OR IGNORE INTO technology(name, category) "
                         "VALUES (?, 'unknown')", (tech,))
    marks = ",".join("?" * len(wanted))
    conn.execute(f"DELETE FROM edge WHERE src_kind = 'resource' AND src_id = ? "
                 f"AND dst_kind = 'technology' AND dst_id NOT IN ({marks})", (uid, *wanted))
    for tech, properties in wanted.items():
        upsert_edge(conn, EdgeSpec(src_kind="resource", src_id=uid, dst_kind="technology",
                                   dst_id=tech, rel_type="USES", properties=properties))
