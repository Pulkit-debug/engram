"""Engram MCP server: ten tools over stdio.

  blast_radius    what an operation would hit, before running it
  infra_context   what one service, resource or file is
  dependents_of   what relies on it
  service_map     which services depend on which
  trace_env_var   where an env var is defined and read
  infra_diff      infrastructure files changed lately
  verify_context  whether an Engram-written AGENTS.md is intact
  remember / recall / forget   notes that outlive a session

Run with `engram-mcp`, `engram serve` or `python -m engram.mcp_server`.

The logic lives in `engram.mcp_tools` and `engram.safety`. This module opens the
database for each call, so a later `engram index` or `engram clear` is seen at
once, and turns every failure into an answer the agent can act on.
"""

from __future__ import annotations

import functools
import logging
import sqlite3
from contextlib import contextmanager
from typing import Annotated, Any, Callable, Iterator

from mcp.types import ToolAnnotations
from pydantic import Field, ValidationError

try:
    from mcp.server.mcpserver import MCPServer as FastMCP  # mcp 2.x
    from mcp.server.mcpserver.exceptions import ToolError
except ModuleNotFoundError:
    from mcp.server.fastmcp import FastMCP  # mcp 1.x
    from mcp.server.fastmcp.exceptions import ToolError

from engram.config import Config, EngramError, load_config
from engram.db import compact_if_pending, explain_error, open_db
from engram.mcp_tools.respond import ToolProblem, clean, dump

logger = logging.getLogger(__name__)

INSTRUCTIONS = """\
Engram indexes the infrastructure files on this machine (Dockerfiles, Compose, Kubernetes, Helm, \
Terraform, CloudFormation, CI pipelines, .env files) and answers questions about them: what \
exists, which environment it belongs to, and what depends on it.

- Before deleting, destroying or overwriting infrastructure, call blast_radius with the exact \
command. On `block`, do not run it: show the user the reasons and let them decide. On `confirm`, \
ask the user first.
- For "what is X", "what uses X" and "where is X set", infra_context, dependents_of and \
trace_env_var answer across every indexed repo in one call.
- Engram knows what `engram index` last read, not the live state of a cluster or cloud account, \
unless that was imported. "Nothing found" means "not in the index", not "safe" or "unused".
- Credentials are shown as <redacted>.\
"""


class _Server(FastMCP):
    """Rejected arguments get the same JSON errors as everything else."""

    async def call_tool(self, name: str, arguments: dict[str, Any], *args: Any, **kwargs: Any):
        try:
            return await super().call_tool(name, arguments, *args, **kwargs)
        except ToolError as exc:
            if not isinstance(exc.__cause__, ValidationError):
                raise
            problems = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.__cause__.errors()]
            # ToolError text reaches the client as it is, marked as an error.
            raise ToolError(dump({"error": "bad_arguments", "message": "; ".join(problems),
                                  **_ON_ERROR.get(name, {})})) from None


mcp = _Server(name="engram", instructions=INSTRUCTIONS, log_level="WARNING")

# A tool that failed must not read as a go-ahead.
_ON_ERROR: dict[str, dict[str, Any]] = {
    "blast_radius": {"action": "confirm", "risk_tier": "unknown",
                     "hint": "Treat this as unassessed: ask the user before running the operation."},
}


def _tool(*, writes: bool = False, deletes: bool = False) -> Callable:
    """Register a function that returns a payload as a tool that returns JSON text."""

    def register(fn: Callable[..., dict[str, Any]]) -> Callable[..., str]:
        @functools.wraps(fn)
        def call(*args: Any, **kwargs: Any) -> str:
            try:
                return dump(fn(*args, **kwargs))
            except ToolProblem as exc:
                payload = exc.payload
            except EngramError as exc:
                payload = {"error": exc.code, "message": str(exc)}
            except Exception:
                logger.exception("%s failed", fn.__name__)
                payload = {"error": "internal_error",
                           "message": f"{fn.__name__} failed inside Engram. The details are in "
                                      "the server's stderr log."}
            return dump({**payload, **_ON_ERROR.get(fn.__name__, {})})

        call.__annotations__ = {**fn.__annotations__, "return": "str"}
        annotations = ToolAnnotations.model_validate({
            "readOnlyHint": not writes, "destructiveHint": deletes,
            "idempotentHint": True, "openWorldHint": False})
        # Without structured_output=False the JSON would be sent twice.
        mcp.tool(annotations=annotations, structured_output=False)(call)
        return call

    return register


@contextmanager
def _graph(*, needs_index: bool = True, create: bool = False
           ) -> Iterator[tuple[sqlite3.Connection, Config]]:
    """Config and database for one call."""
    from engram.mcp_tools.targets import require_graph

    config = load_config()
    if not create and not config.db_path.exists():
        raise ToolProblem("not_indexed", f"There is no Engram database at {config.db_path} yet.",
                          hint="Run `engram index --path <repo directory>`, then call this again.")
    conn = open_db(config)
    try:
        if needs_index:
            require_graph(conn)
        yield conn, config
    except sqlite3.Error as exc:
        raise explain_error(exc, config.db_path) from exc
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Tools. The docstrings are what the agent reads.
# ---------------------------------------------------------------------------

@_tool()
def blast_radius(
    operation: Annotated[str, Field(description=(
        "The full shell command (\"terraform destroy\", \"kubectl delete deploy payments -n prod\") "
        "or a short description of the operation."))],
    target: Annotated[str, Field(description=(
        "What it acts on, if `operation` does not name it: a resource name, terraform address, "
        "kind/name or path."))] = "",
    cwd: Annotated[str, Field(description=(
        "Absolute path of the directory the command runs in. Needed for commands that act on "
        "their directory (terraform, docker compose) and for relative paths."))] = "",
    namespace: Annotated[str, Field(description="Kubernetes namespace, if not in the command.")] = "",
) -> dict[str, Any]:
    """Check what an infrastructure command would affect. Call it before running anything that deletes, destroys or changes infrastructure.

    Returns `action`:
    - "block": destructive and in production, or many things depend on it. Do not run it; show the user the reasons.
    - "confirm": destructive in any other or unknown environment, or changes production. Ask the user first.
    - "proceed": read-only, not an infrastructure command, or a change that nothing ties to staging or production. `reasons` says which, and whether the target is in the index at all.
    Also returns the reasons, environment, resources matched and what depends on them. It only assesses; it never runs the command.
    """
    from engram.mcp_tools.assessment import build_assessment

    operation = clean(operation, "operation", limit=20_000)
    target, cwd, namespace = clean(target, "target"), clean(cwd, "cwd"), clean(namespace, "namespace")
    if not operation:
        raise ToolProblem("bad_arguments", "operation is empty. Pass the command to assess.")
    try:
        with _graph() as (conn, _):
            return build_assessment(conn, operation, target, cwd=cwd, namespace=namespace)
    except (ToolProblem, EngramError) as exc:
        # Names, paths and namespaces still say something without the graph.
        return build_assessment(None, operation, target, cwd=cwd, namespace=namespace,
                                graph_problem=str(exc))


@_tool()
def infra_context(
    target: Annotated[str, Field(description=(
        "Resource or service name (\"payments\"), kind/name (\"deployment/payments\"), terraform "
        "address (\"aws_db_instance.main\"), or a file or directory path, absolute or partial."))],
    token_budget: Annotated[int, Field(description=(
        "Approximate size limit of the answer in tokens, 150 to 12000."))] = 2000,
) -> dict[str, Any]:
    """Describe one service, resource or file: where it is defined in every format, its environment and risk tier, what it depends on, the env vars defined and read in its files, and recent changes. Use it instead of opening the files one by one.

    If the answer had to be shortened, `omitted` says how many entries are missing and `_compression` which details; raise token_budget to get them.
    """
    from engram.mcp_tools.context import build_infra_context

    with _graph() as (conn, _):
        return build_infra_context(conn, _required(target, "target"), token_budget=token_budget)


@_tool()
def trace_env_var(
    name: Annotated[str, Field(description="Variable name, for example DATABASE_URL.")],
) -> dict[str, Any]:
    """Find every file that defines an environment variable and every file that reads it, across all indexed repos. Hosts and plain settings are shown; credentials are redacted."""
    from engram.mcp_tools.lookups import build_env_trace

    with _graph() as (conn, _):
        return build_env_trace(conn, _required(name, "name"))


@_tool()
def dependents_of(
    target: Annotated[str, Field(description=(
        "Resource or service name, kind/name, terraform address, technology (\"postgres\"), env "
        "var name, or file path."))],
) -> dict[str, Any]:
    """List what depends on something: which services use Postgres, what reads this env var, what would notice if this database went away. Production dependents come first.

    `via` names the resource or env var that links them when the dependency is indirect.
    """
    from engram.mcp_tools.dependents import build_dependents

    with _graph() as (conn, _):
        return build_dependents(conn, _required(target, "target"))


@_tool()
def infra_diff(
    days: Annotated[int, Field(description="How many days to look back, 1 to 3650.")] = 7,
) -> dict[str, Any]:
    """List indexed files modified in the last N days, newest first, by file modification time as of the last `engram index` (`indexed_at`). A fresh git clone makes every file look new."""
    from engram.mcp_tools.lookups import build_infra_diff

    with _graph() as (conn, _):
        return build_infra_diff(conn, days)


@_tool()
def service_map(
    scope: Annotated[str, Field(description=(
        "\"all\", or one service name to get just that service and its direct neighbours."))] = "all",
) -> dict[str, Any]:
    """Map which services depend on which, as an adjacency list and a Mermaid diagram. Resources that share a name count as one service. A large map is cut to the production and best-connected services, and `omitted` says how many were left out."""
    from engram.mcp_tools.service_map import build_service_map

    with _graph() as (conn, _):
        return build_service_map(conn, clean(scope, "scope"))


@_tool()
def verify_context(
    file_path: Annotated[str, Field(description="Path to the AGENTS.md, CLAUDE.md or INFRA.md.")],
) -> dict[str, Any]:
    """Check that the section Engram wrote into an AGENTS.md, CLAUDE.md or INFRA.md has not been edited since. `status` is "verified", "tampered" or "unverifiable" (nothing to check against; `message` says why). `up_to_date` says whether the index still agrees with it. Text outside that section is not checked."""
    from engram.mcp_tools.lookups import build_verification

    with _graph(needs_index=False) as (conn, config):
        return build_verification(conn, config, clean(file_path, "file_path"))


@_tool(writes=True)
def remember(
    content: Annotated[str, Field(description=(
        "The fact itself, specific enough to make sense in another session. Up to 10000 characters."))],
    memory_type: Annotated[str, Field(
        description="What kind of note it is.",
        json_schema_extra={"enum": ["observation", "decision", "convention", "error", "runbook"]},
    )] = "observation",
    service: Annotated[str, Field(description="Service it is about, if any.")] = "",
    project: Annotated[str, Field(description="Project path it is about, if any.")] = "",
    file_path: Annotated[str, Field(description="File it is about, if any.")] = "",
) -> dict[str, Any]:
    """Save a note about this infrastructure for later sessions: a decision, a convention, an incident, a runbook step. blast_radius shows "error" and "runbook" notes that mention its target. Credentials are redacted before saving. Returns the note's id."""
    from engram.mcp_tools import memory

    content = clean(content, "content", limit=memory.MAX_CONTENT)
    with _graph(needs_index=False, create=True) as (conn, _):
        return memory.remember(conn, content, clean(memory_type, "memory_type") or "observation",
                               clean(service, "service"), clean(project, "project"),
                               clean(file_path, "file_path"))


@_tool()
def recall(
    query: Annotated[str, Field(description=(
        "Words to look for, in any order. Empty lists the most recent notes."))] = "",
    service: Annotated[str, Field(description="Only notes saved for this service.")] = "",
    limit: Annotated[int, Field(description="How many notes to return, 1 to 50.")] = 10,
) -> dict[str, Any]:
    """Search saved notes. The ones that match the most query words come first."""
    from engram.mcp_tools import memory

    with _graph(needs_index=False, create=True) as (conn, _):
        return memory.recall(conn, clean(query, "query"), clean(service, "service"), limit)


@_tool(writes=True, deletes=True)
def forget(
    memory_id: Annotated[str, Field(description="Id returned by recall or remember.")],
) -> dict[str, Any]:
    """Permanently delete one saved note."""
    from engram.mcp_tools import memory

    with _graph(needs_index=False, create=True) as (conn, _):
        return memory.forget(conn, clean(memory_id, "memory_id"))


def _required(value: str, name: str) -> str:
    value = clean(value, name)
    if not value:
        raise ToolProblem("bad_arguments", f"{name} is empty.")
    return value


# ---------------------------------------------------------------------------
# Lifecycle.
# ---------------------------------------------------------------------------

def run_server() -> None:
    """Start the MCP server with stdio transport."""
    try:
        # Upgrade an older database now, not in the middle of the first call. A broken
        # config or database is reported by the tools, so the server starts anyway.
        config = load_config()
        if config.db_path.exists():
            conn = open_db(config)
            compact_if_pending(conn)
            conn.close()
    except (EngramError, sqlite3.Error) as exc:
        logger.warning("%s", exc)
    mcp.run(transport="stdio")


def main() -> None:
    run_server()


if __name__ == "__main__":
    main()
