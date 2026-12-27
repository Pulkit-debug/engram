"""Engram CLI — minimal surface for v0.2.0.

  engram init    — create config, prepare data dir
  engram status  — graph stats
  engram serve   — start the MCP server
  engram assess  — debug entrypoint for blast_radius from the terminal
"""

from __future__ import annotations

import logging
import sqlite3
import sys

import click
from rich.console import Console
from rich.table import Table

from engram.config import EngramError, add_watch_paths, load_config, write_default_user_config
from engram.db import explain_error, integrity_check, open_db, schema_version
from engram.host import utf8_pipes

console = Console()
logger = logging.getLogger(__name__)


class _Cli(click.Group):
    """Show an EngramError as a one-line message, from whichever command raised it."""

    def invoke(self, ctx: click.Context):
        try:
            return super().invoke(ctx)
        except EngramError as exc:
            raise click.ClickException(str(exc)) from exc


@click.group(cls=_Cli)
@click.option("--debug", is_flag=True, help="Verbose logging")
@click.version_option()
def cli(debug: bool) -> None:
    """Engram — Local-first DevOps context and blast-radius layer for AI agents."""
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )


@cli.command()
@click.option("--path", "-p", "paths", multiple=True,
              type=click.Path(exists=True, file_okay=False),
              help="Directory to watch: saved to watch_paths and indexed now. Repeatable.")
@click.pass_context
def init(ctx: click.Context, paths: tuple[str, ...]) -> None:
    """Create the config file and database. With --path, also index your repos."""
    from pathlib import Path

    cfg_path = write_default_user_config()
    if paths:
        for added in add_watch_paths([Path(p) for p in paths]):
            console.print(f"[green]Watching[/green] {added}", soft_wrap=True)
    cfg = load_config()
    open_db(cfg).close()
    if paths:
        ctx.invoke(index, paths=paths, force=False)

    steps = ["[bold]engram mcp install --target all[/bold]  (register Engram with your agents)",
             "[bold]engram hook-install[/bold]  (have Claude Code run engram-hook before each "
             "shell command, so destructive ones are checked; undo with engram hook-uninstall)"]
    if not cfg.watch_paths:
        steps.insert(0, "[bold]engram init --path ~/code[/bold]  "
                        "(index the directory that holds your repos)")
    console.print("\n[bold green]Engram is ready.[/bold green]")
    console.print(f"  Config:    {cfg_path}", soft_wrap=True)
    console.print(f"  Database:  {cfg.db_path}", soft_wrap=True)
    console.print("\n[bold]Next:[/bold]")
    for n, step in enumerate(steps, 1):
        console.print(f"  {n}. {step}", soft_wrap=True)


@cli.command()
def status() -> None:
    """Show database stats and integrity."""
    from engram.db import compact_if_pending
    from engram.graph import graph_stats

    cfg = load_config()
    if not cfg.db_path.exists():
        console.print(
            "[yellow]No database yet. Run [bold]engram init[/bold] first.[/yellow]"
        )
        return
    conn = open_db(cfg)
    compact_if_pending(conn)
    stats = graph_stats(conn)

    table = Table(title="Engram Status", border_style="green")
    table.add_column("Table", style="bold")
    table.add_column("Rows", justify="right")
    for k, v in stats.items():
        table.add_row(k, str(v))
    console.print(table)

    ok = integrity_check(conn)
    console.print(f"  Integrity: [{'green' if ok else 'red'}]{ 'ok' if ok else 'CORRUPTED'}[/{'green' if ok else 'red'}]")
    console.print(f"  Schema:    v{schema_version(conn)}")
    console.print(f"  Database:  {cfg.db_path}", soft_wrap=True)
    if not ok:
        console.print("  Run [bold]engram clear[/bold], then [bold]engram index[/bold], to rebuild it.")
        sys.exit(1)


@cli.command()
@click.option("--path", "-p", "paths", multiple=True, type=click.Path(exists=True, file_okay=False),
              help="Path(s) to index. Repeatable. Overrides watch_paths.")
@click.option("--force", is_flag=True, help="Re-index files regardless of content hash.")
def index(paths: tuple[str, ...], force: bool) -> None:
    """Crawl filesystem, extract resources/entities, build the graph.

    Only new and changed files are read. Files deleted from disk leave the graph,
    unless their directory cannot be read right now.
    """
    import time
    from pathlib import Path
    from engram.crawler import index_paths

    cfg = load_config()
    conn = open_db(cfg)
    target_paths = [Path(p) for p in paths] if paths else cfg.watch_paths
    if not target_paths:
        console.print("[yellow]No paths to index. Pass --path or edit ~/.engram/config.yaml.[/yellow]")
        sys.exit(1)

    console.print(f"\n[bold]Indexing[/bold] {len(target_paths)} path(s)...")
    for p in target_paths:
        console.print(f"  - {p}", markup=False, soft_wrap=True)
    t0 = time.time()
    with console.status("[bold green]Crawling..."):
        stats = index_paths(conn, cfg, paths=target_paths, force=force)
    elapsed = time.time() - t0

    table = Table(title="Indexing Complete", border_style="green", show_header=False)
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")
    table.add_row("Files scanned",       str(stats.files_scanned))
    table.add_row("Files indexed",       str(stats.files_indexed))
    table.add_row("Files skipped",       str(stats.files_skipped))
    if stats.files_pruned:
        table.add_row("Deleted files removed", str(stats.files_pruned))
    if stats.files_failed:
        table.add_row("Files failed",    str(stats.files_failed))
    table.add_row("Projects found",      str(stats.projects_found))
    table.add_row("Resources extracted", str(stats.resources_extracted))
    table.add_row("Entities extracted",  str(stats.entities_extracted))
    table.add_row("Edges created",       str(stats.edges_created))
    table.add_row("Technologies",        str(len(stats.technologies)))
    table.add_row("Time",                f"{elapsed:.1f}s")
    console.print(table)

    if stats.extractor_hits:
        ext_table = Table(title="Extractor Coverage", border_style="cyan")
        ext_table.add_column("Extractor", style="bold")
        ext_table.add_column("Files", justify="right")
        for name, n in sorted(stats.extractor_hits.items(), key=lambda x: -x[1]):
            ext_table.add_row(name, str(n))
        console.print(ext_table)

    for warning in stats.warnings[:20]:
        console.print(f"! {warning}", style="yellow", markup=False, soft_wrap=True)
    if len(stats.warnings) > 20:
        console.print(f"! ... and {len(stats.warnings) - 20} more", style="yellow", markup=False)
    if stats.warnings and not stats.files_scanned:
        sys.exit(1)     # nothing could be read, so the graph is as old as before


@cli.command()
@click.option("--keep-memory", is_flag=True,
              help="Delete only what `engram index` and the import commands can rebuild. "
                   "Keeps memories, your annotations, and the records `engram unlabel` needs.")
@click.option("--yes", "-y", is_flag=True, help="Do not ask for confirmation.")
def clear(keep_memory: bool, yes: bool) -> None:
    """Empty the database. Without --keep-memory this includes your memories."""
    from engram.db import DatabaseError, clear_db, delete_db_files, user_data_counts

    cfg = load_config()
    if not cfg.db_path.exists():
        console.print(f"Nothing to clear: no database at {cfg.db_path}", soft_wrap=True)
        return

    conn, damaged = None, False
    try:
        conn = open_db(cfg)
        counts = user_data_counts(conn)
    except (DatabaseError, sqlite3.DatabaseError) as exc:
        if isinstance(exc, DatabaseError) and exc.code != "database_corrupt":
            raise
        damaged, counts = True, {}
    if damaged and keep_memory:
        raise click.ClickException(
            f"{cfg.db_path} is damaged, so the memories in it cannot be kept. Copy the file "
            "somewhere safe if you want to try a recovery, then run `engram clear` without "
            "--keep-memory.")

    console.print(f"This deletes the infrastructure graph in {cfg.db_path}.", soft_wrap=True)
    console.print("  `engram index` rebuilds it from your files. Imported cloud and cluster "
                  "resources need their import command again.")
    if damaged:
        console.print("[red]  The database is damaged. Any memories and annotations in it are lost.[/red]")
    present = [f"{n} {label}" for label, n in counts.items() if n]
    if present and keep_memory:
        console.print(f"  Kept: {', '.join(present)}.")
    elif present:
        console.print(f"[red]  This also deletes {', '.join(present)}. Nothing can rebuild those. "
                      "Pass --keep-memory to keep them.[/red]")
    if not yes:
        click.confirm("Continue?", abort=True)

    try:
        if conn is None or damaged:
            raise sqlite3.DatabaseError("damaged")
        clear_db(conn, keep_user_data=keep_memory)
    except sqlite3.OperationalError as exc:
        raise explain_error(exc, cfg.db_path) from exc
    except sqlite3.DatabaseError:
        if keep_memory:
            raise
        if conn is not None:
            conn.close()
        delete_db_files(cfg.db_path)
        conn = open_db(cfg)
    conn.close()
    console.print(f"[green]Cleared {cfg.db_path}[/green]", soft_wrap=True)


@cli.command(name="emit-agents-md")
@click.option("--target", "-t", "target_path", type=click.Path(dir_okay=False),
              default="AGENTS.md", show_default=True,
              help="File to write or update: AGENTS.md, CLAUDE.md, INFRA.md, ...")
@click.option("--force", is_flag=True,
              help="Overwrite the engram section even if someone edited it.")
def emit_agents_md(target_path: str, force: bool) -> None:
    """Write a short infrastructure summary into AGENTS.md for agents without MCP.

    Covers what is indexed in the directory of the target file. Only the text between
    the engram markers is touched; the rest of the file is yours.

    Exit codes: 0 written or already up to date, 2 refused.
    """
    from pathlib import Path
    from engram.output.codified import upsert_agents_md
    from engram.ui import say

    cfg = load_config()
    try:
        result = upsert_agents_md(open_db(cfg), cfg, Path(target_path), force=force)
    except OSError as exc:
        raise click.ClickException(f"{exc.filename or target_path}: {exc.strerror}") from exc
    if result["action"] in ("tampered", "malformed"):
        say(("REFUSED", "red"), f": {result['path']}: {result['reason']}.", err=True)
        if result["action"] == "tampered":
            say(f"See the edit with `engram check-drift --diff --target {target_path}`. "
                "To overwrite it, add --force.", err=True)
        sys.exit(2)
    say((result["action"], "yellow" if result["action"] == "unchanged" else "green"),
        f": {result['path']}")


@cli.command(name="check-drift")
@click.option("--target", "-t", "target_path", type=click.Path(dir_okay=False),
              default="AGENTS.md", show_default=True, help="A file `emit-agents-md` wrote.")
@click.option("--diff", is_flag=True, help="Show what would change.")
def check_drift(target_path: str, diff: bool) -> None:
    """Check whether the engram section of a file still matches the index.

    Compares with the last `engram index`, so run that first, for example in CI.

    Exit codes: 0 up to date, 1 out of date, 2 nothing to compare.
    """
    from pathlib import Path
    from engram.output.codified import detect_drift, render_drift_diff
    from engram.ui import say

    cfg = load_config()
    conn = open_db(cfg)
    try:
        result = detect_drift(conn, cfg, Path(target_path))
    except (EngramError, OSError) as exc:
        say(("ERROR", "red"), f": {exc}", err=True)
        sys.exit(2)
    if result["status"] == "current":
        say(("up to date", "green"), f": {result['path']}")
        return
    if result["status"] != "drift":
        say(("ERROR", "red"), f": {result['path']}: {result['reason']}.", err=True)
        sys.exit(2)
    say(("DRIFT", "yellow"), f": {result['path']}: {result['reason']}.")
    if diff:
        for line in render_drift_diff(conn, Path(target_path)).split("\n"):
            say((line, {"+": "green", "-": "red"}.get(line[:1], "")))
    else:
        say("Add --diff to see the change, or run `engram emit-agents-md` to apply it.")
    sys.exit(1)


@cli.command()
@click.option("--target", "-t", "target_kind",
              type=click.Choice(["k8s", "terraform", "all"]),
              default="all", show_default=True,
              help="Which source files to label.")
@click.option("--apply", "apply_flag", is_flag=True,
              help="Write to the source files. Without this, nothing is changed.")
@click.option("--only-red", is_flag=True, help="Only label production resources.")
@click.option("--diff", is_flag=True, help="Show the exact change to each file.")
@click.option("--verbose", "-v", is_flag=True, help="List every skipped resource.")
def label(target_kind: str, apply_flag: bool, only_red: bool, diff: bool, verbose: bool) -> None:
    """Write environment and risk labels into Kubernetes and Terraform source files.

    DRY RUN unless you pass --apply. Labels go into metadata.labels and into literal
    `tags = {...}` maps, for resources whose environment is known. Anything that cannot
    be edited with certainty is skipped with a reason: templates, generated or
    third-party files, shared YAML anchors, `merge(...)`, and files that changed since
    `engram index`. `engram unlabel` takes the labels out again.
    """
    from engram.output.annotate import apply_plan, plan_annotations
    from engram.ui import say

    conn = open_db(load_config())
    plan = plan_annotations(conn, target_kind=target_kind, only_red=only_red)
    if not plan.ops and not plan.skipped:
        say(("No Kubernetes or Terraform resources are indexed. ", "yellow"),
            "Run `engram index --path <repo>` first.")
        return
    result = apply_plan(conn, plan, dry_run=not apply_flag)
    verb = "Labelled" if apply_flag else "DRY RUN: would label"
    say((f"{verb} {result['labelled']} resource(s) in {len(result['changed'])} file(s)",
         "green" if apply_flag else "yellow"),
        f", {len(result['noop'])} file(s) already up to date.")
    skipped = [(f"{kind}  {path}", why) for kind, path, why in plan.skipped]
    skipped += [(f"{name}  {path}" if name else path, why) for path, name, why in result["skipped"]]
    _report_file_edits(result, skipped, diff=diff, verbose=verbose)
    if any(why == "environment unknown" for _, why in skipped):
        say("  Set an environment with `engram annotate <resource> --env production`.")
    if result["changed"] and not apply_flag:
        say("Nothing was written. Add --apply to write, --diff to see the exact change.")
    if result["errors"]:
        sys.exit(1)


@cli.command()
@click.option("--apply", "apply_flag", is_flag=True,
              help="Remove the labels. Without this, nothing is changed.")
@click.option("--diff", is_flag=True, help="Show the exact change to each file.")
def unlabel(apply_flag: bool, diff: bool) -> None:
    """Remove every label `engram label` added, from all indexed files.

    DRY RUN unless you pass --apply. Only engram's own keys are removed; the rest of
    each file stays as it is, including edits made after labelling.
    """
    from engram.output.annotate import unlabel_all
    from engram.ui import say

    result = unlabel_all(open_db(load_config()), dry_run=not apply_flag)
    verb = "Removed labels from" if apply_flag else "DRY RUN: would remove labels from"
    say((f"{verb} {len(result['changed'])} file(s).", "green" if apply_flag else "yellow"))
    _report_file_edits(result, [(p, why) for p, _, why in result["skipped"]],
                       diff=diff, verbose=True)
    if result["changed"] and not apply_flag:
        say("Nothing was written. Add --apply to write, --diff to see the exact change.")
    if result["errors"]:
        sys.exit(1)


def _report_file_edits(result: dict, skipped: list[tuple[str, str]], *,
                       diff: bool, verbose: bool) -> None:
    import difflib
    from engram.ui import say

    for path in result["changed"]:
        say("  ", path)
        if diff:
            before, after = (t.splitlines() for t in result["diffs"][path])
            for line in list(difflib.unified_diff(before, after, n=1, lineterm=""))[2:]:
                say("    ", (line, {"+": "green", "-": "red"}.get(line[0], "dim")))
    for path, why in result["errors"]:
        say(("  error: ", "red"), f"{path}: {why}", err=True)
    if skipped:
        say(f"Skipped {len(skipped)}:")
        by_reason: dict[str, list[str]] = {}
        for what, why in skipped:
            # "tags is an expression (merge(var.a, ...))" counts as one reason.
            short, _, rest = why.partition(" (")
            key = short + rest[rest.rfind(")") + 1:] if rest else why
            by_reason.setdefault(key, []).append(what if key == why else f"{what}: {why}")
        for why, items in sorted(by_reason.items(), key=lambda kv: -len(kv[1])):
            say(f"  {len(items):5}  {why}")
            for what in items if verbose else []:
                say("           ", (what, "dim"))


@cli.command()
def serve() -> None:
    """Start the MCP server on stdin/stdout. Your agent runs this, not you."""
    # stdout carries the protocol, so anything for a person goes to stderr.
    if sys.stdin.isatty():
        click.echo("Engram MCP server: waiting for a client on stdin. Ctrl+C stops it.", err=True)
    try:
        from engram.mcp_server import run_server
        run_server()
    except KeyboardInterrupt:
        pass


@cli.command()
@click.argument("target", required=True)
@click.option("--env", "environment", default=None,
              help="Set environment (production / staging / dev / ...).")
@click.option("--owner", default=None, help="Owning team / person.")
@click.option("--runbook", default=None, help="URL of the on-call runbook.")
@click.option("--note", default=None, help="Free-text note shown in assess output.")
@click.option("--key", "extra_key", default=None, help="Custom annotation key.")
@click.option("--value", "extra_value", default=None,
              help="Custom annotation value (paired with --key).")
@click.option("--remove", is_flag=True, default=False,
              help="Remove all annotations of this target, or only the one named by --key.")
def annotate(target: str, environment: str | None, owner: str | None,
             runbook: str | None, note: str | None,
             extra_key: str | None, extra_value: str | None,
             remove: bool) -> None:
    """Bolt your knowledge onto a discovered resource.

    For everything Engram can't auto-detect (click-ops ECS services, an EC2
    that "just runs prod", an RDS with no tags), tell Engram once. Every
    future `assess` and `infra_context` call uses the annotation.

    The TARGET can be:

        \b
        resource UID:               46c1f3e828e25c97f2cf
        kind + name:                aws:rds:DBInstance:payments-prod
        kind + namespace + name:    k8s:Deployment:prod:payments
        bare name (if unique):      payments-prod
        cloud id:                   i-0123456789abcdef0, or an ARN

    Without any option, the current annotations are shown.

    Examples:

        \b
        engram annotate aws:rds:DBInstance:payments-prod --env production --owner platform
        engram annotate k8s:Deployment:prod:payments --runbook https://example.com/run
        engram annotate ec2-12345 --note "legacy box, ssh as ubuntu, redeploy via fab"
    """
    from engram.db import transaction
    from engram.graph import get_user_annotations, remove_user_annotation, upsert_user_annotation
    from engram.ui import say

    updates = {} if remove else _annotation_updates(environment, owner, runbook, note,
                                                    extra_key, extra_value)
    if remove and any(v is not None for v in (environment, owner, runbook, note, extra_value)):
        raise click.UsageError("--remove takes only --key NAME, to remove that annotation.")
    cfg = load_config()
    if not cfg.db_path.exists():
        raise click.ClickException("No database yet. Run `engram init` first.")
    conn = open_db(cfg)
    target_uid = _resolve_annotation_target(conn, target)

    if remove:
        n = remove_user_annotation(conn, target_uid, extra_key)
        say((f"Removed {n} annotation(s)", "green"), f" from {target_uid}.")
        return
    if updates:
        with transaction(conn):
            for key, value in updates.items():
                upsert_user_annotation(conn, target_uid=target_uid, key=key, value=value)
        say(("Annotated", "green"), f" {target_uid} with: ",
            ", ".join(f"{k}={v!r}" for k, v in updates.items()))
        return
    existing = get_user_annotations(conn, target_uid)
    if not existing:
        say("No annotations yet. Set one with --env, --owner, --runbook, --note, or --key/--value.")
    for key, value in sorted(existing.items()):
        say((f"{key}: ", "bold"), value)


def _annotation_updates(environment: str | None, owner: str | None, runbook: str | None,
                        note: str | None, extra_key: str | None,
                        extra_value: str | None) -> dict[str, str]:
    from urllib.parse import urlsplit

    from engram.safety.blast_radius import infer_environment_from_path

    if (extra_key is None) != (extra_value is None):
        raise click.UsageError("--key and --value belong together.")
    given = {"environment": environment, "owner": owner, "runbook": runbook, "note": note}
    if extra_key is not None:
        given[{"env": "environment"}.get(extra_key.strip(), extra_key.strip())] = extra_value
    updates = {k: v.strip() for k, v in given.items() if v is not None}
    for key, value in updates.items():
        if not key or not value:
            raise click.UsageError(f"The value of '{key}' is empty. To delete an annotation, use "
                                   "--remove --key NAME.")
    if "environment" in updates:
        # "prod" and "PRD" have to count as production.
        known = infer_environment_from_path(updates["environment"])
        updates["environment"] = known or updates["environment"].lower()
    if "runbook" in updates:
        try:
            url = urlsplit(updates["runbook"])
            valid = url.scheme in ("http", "https") and bool(url.hostname)
        except ValueError:
            valid = False
        if not valid:
            raise click.UsageError(f"--runbook needs an http(s) URL, not {updates['runbook']!r}.")
    return updates


def _resolve_annotation_target(conn, target: str) -> str:
    """The uid of the one resource that TARGET names. Fails if it is none, or several."""
    from engram.safety.resolve import resolve

    columns = "SELECT uid, kind, name, namespace, file_path FROM resource WHERE "
    # Names contain colons and slashes (system:node, /prod/db/url), so compare whole strings.
    for where in ("uid = :t",
                  "kind || ':' || name = :t OR kind || ':' || namespace || ':' || name = :t",
                  "name = :t",
                  "json_valid(properties) AND :t IN (json_extract(properties, '$.native_id'), "
                  "json_extract(properties, '$.arn'), json_extract(properties, '$.id'))"):
        found = conn.execute(f"{columns}{where} ORDER BY kind, namespace, file_path",
                             {"t": target}).fetchall()
        if found:
            break
    else:
        found = resolve(conn, target)[0]
    if len(found) == 1:
        return found[0]["uid"]
    if not found:
        raise click.ClickException(
            f"No resource matched '{target}'. `engram annotate --help` lists the accepted forms.")
    listed = "\n".join(f"  {r['uid']}  {r['kind']}  {r['name']}  {r['namespace'] or '-'}  "
                       f"{r['file_path']}" for r in found[:20])
    more = f"\n  ... and {len(found) - 20} more" if len(found) > 20 else ""
    raise click.ClickException(f"'{target}' matches {len(found)} resources. Pass the uid of the "
                               f"one you mean:\n{listed}{more}")


@cli.command(name="infer")
@click.option("--min-score", default=0.6, show_default=True, type=click.FloatRange(0, 1),
              help="Drop matches below this score. An exact host or id scores 1.0, a bare name "
                   "in a variable such as UPLOADS_BUCKET 0.8.")
def infer(min_score: float) -> None:
    """Link files to the cloud resources their variables point at.

    Compares the value of every environment variable in the graph with the
    endpoints, ARNs, bucket names and DNS records of the imported cloud
    resources. A match becomes a DEPENDS_ON edge from the file to the resource.

    `engram index` and `engram import-cloud` already do this. The edges are
    rebuilt each time, so one goes away when the value changes.
    """
    from engram.inference.value_match import infer_value_matches

    cfg = load_config()
    if not cfg.db_path.exists():
        raise click.ClickException("No database yet. Run `engram init` first.")
    stats = infer_value_matches(open_db(cfg), min_score=min_score)

    table = Table(title="Value-Match Inference", border_style="green", show_header=False)
    table.add_column("Metric", style="bold")
    table.add_column("Count", justify="right")
    for label, count in (
            ("Values scanned", stats.entities_scanned),
            ("Cloud resources to match", stats.resources_indexed),
            ("Dependencies found", stats.edges_inferred),
            ("  new since the last run", stats.edges_new),
            ("  removed, no longer true", stats.edges_removed),
            ("Skipped: score below threshold", stats.skipped_low_score),
            ("Skipped: fits too many resources", stats.skipped_ambiguous)):
        table.add_row(label, str(count))
    console.print(table)
    if not stats.resources_indexed:
        console.print("No cloud resources to match. Run `engram import-cloud` first.")


@cli.command()
@click.argument("operation")
@click.argument("target", required=False, default="")
@click.option("--namespace", "-n", default="", help="Kubernetes namespace of the target.")
@click.option("--cwd", default="", help="Directory the command would run in.  [default: here]")
@click.option("--json", "as_json", is_flag=True, help="Print one JSON object and nothing else.")
def assess(operation: str, target: str, namespace: str, cwd: str, as_json: bool) -> None:
    """Say whether an infrastructure command is safe to run.

    Give the whole command in quotes, or a short operation and a TARGET:

        \b
        engram assess "kubectl delete deployment payments -n prod"
        engram assess "terraform destroy" payments_db

    Nothing is executed. Without an index the answer rests on names and paths only.

    \b
    Exit codes:
      0  proceed
      3  confirm: ask a person first
      4  block: destroys something in production
      1  engram itself failed, so there is no answer
      2  wrong usage
    """
    import json as _json
    import os
    from engram.safety.blast_radius import BlastRadiusResult, assess_command, to_payload
    from engram.safety.blast_radius import assess as _assess
    from engram.ui import say

    if not operation.strip():
        raise click.UsageError("OPERATION is empty.")
    cfg = load_config()
    conn = open_db(cfg) if cfg.db_path.exists() else None
    cwd = os.path.abspath(cwd or os.getcwd())
    codes = {"proceed": 0, "confirm": 3, "block": 4}
    if target:
        result = _assess(conn, operation, target, namespace=namespace, cwd=cwd)
    else:
        found = assess_command(conn, operation, cwd=cwd)
        if found and namespace:
            found = max(_assess(conn, operation, namespace=namespace, cwd=cwd), found,
                        key=lambda r: codes[r.action])
        result = found or BlastRadiusResult(
            operation=operation, operation_class="none", target="",
            reasons=["Nothing in this command touches infrastructure."])
    if conn is None:
        result.reasons.append("Engram has no index yet, so this is judged by names and paths "
                              "only. Run `engram init --path <your repos>`.")

    if as_json:
        click.echo(_json.dumps(to_payload(result), indent=2))
    else:
        color = {"green": "green", "orange": "yellow", "red": "red"}[result.risk_tier]
        say((result.action.upper(), f"bold {color}"), "  (", (result.risk_tier, color), ")  ",
            operation.strip(), f"  {target}" if target else "")
        say()
        for reason in result.reasons:
            say("  - ", reason)
        say()
        say(f"  Environment:  {result.environment or 'unknown'}")
        say(f"  Matched:      {len(result.resolved_resources)}")
        for r in result.resolved_resources[:10]:
            say(f"    {r['kind']} ", (r["name"], "bold"), f"  {r['file_path']}")
        say(f"  Dependents:   {len(result.dependents)}")
        for d in result.dependents[:10]:
            say("    ", (d["label"], "bold"), f"  via {d['rel_type']}",
                f"  {d['file_path']}" if d.get("file_path") not in (None, d["label"]) else "")
        if len(result.dependents) > 10:
            say(f"    and {len(result.dependents) - 10} more (use --json for all)")
        if result.also_removed:
            say(f"  Also removed: {len(result.also_removed)}")
        for ref in result.incident_refs:
            say(f"  Remembered:   {ref['content']}")
    sys.exit(codes[result.action])


@cli.command()
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit the report as JSON.")
@click.option("--max-rows", default=30, show_default=True, type=click.IntRange(min=0),
              help="Max rows per section in the text output.")
def drift(as_json: bool, max_rows: int) -> None:
    """Show resources in cloud but not in IaC, and vice versa.

    The drift report compares cloud-discovered resources (from
    `engram import-cloud` / `engram import-cluster`) against IaC-defined
    resources (from `engram index`), by kind and real name. Production-tier
    untracked resources are highlighted first.

    This is the headline command for click-ops shops: "show me every
    production resource that was clicked into existence and has no
    Terraform / Helm / K8s manifest behind it."

    \b
    Exit codes, with and without --json:
        0  no drift
        1  drift
        2  nothing to compare: no cloud resources were imported
    """
    import json as _json

    from engram.drift import NO_CLOUD_DATA, DriftReport, detect_drift, render_drift

    cfg = load_config()
    report = (detect_drift(open_db(cfg)) if cfg.db_path.exists()
              else DriftReport(has_cloud_data=False))
    if as_json:
        click.echo(_json.dumps({**report.as_dict(),
                                **({} if report.has_cloud_data else {"error": NO_CLOUD_DATA})},
                               indent=2))
    else:
        text = render_drift(report, max_rows=max_rows)
        # A Windows code page has no "❗".
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        click.echo(text.encode(encoding, "replace").decode(encoding))
    sys.exit(report.exit_code)


@cli.command(name="dependents")
@click.argument("target")
def dependents_cmd(target: str) -> None:
    """What depends on TARGET? Prints JSON (same answer as the MCP tool)."""
    from engram.mcp_server import dependents_of
    click.echo(dependents_of(target))


@cli.command(name="context")
@click.argument("target")
@click.option("--token-budget", default=2000, show_default=True, help="Approximate size limit.")
def context_cmd(target: str, token_budget: int) -> None:
    """Everything known about a service, file or folder. Prints JSON."""
    from engram.mcp_server import infra_context
    click.echo(infra_context(target, token_budget))


@cli.command(name="env")
@click.argument("name")
def env_cmd(name: str) -> None:
    """Where is the environment variable NAME set and used? Prints JSON."""
    from engram.mcp_server import trace_env_var
    click.echo(trace_env_var(name))


@cli.command(name="hook")
def hook_cmd() -> None:
    """Read a Claude Code PreToolUse payload from stdin and answer allow, ask or deny.

    This is the enforcement primitive — the harness-layer gate that
    turns Engram from advice into blocking safety. Not normally invoked
    directly; instead, install it into Claude Code with:

        engram hook-install --target claude-code

    \b
    allow  exit 0, no output
    ask    exit 0, JSON on stdout (Claude Code asks you first)
    deny   exit 2, reasons on stderr (Claude Code refuses the call)

    Override: start Claude Code with ENGRAM_HOOK_ALLOW=red (logged).
    Strict mode: ENGRAM_HOOK_STRICT=1 denies when Engram itself fails.
    """
    from engram.hook.main import run
    sys.exit(run())


@cli.command(name="hook-install")
@click.option("--target", default="claude-code",
              type=click.Choice(["claude-code"]),
              show_default=True,
              help="Agent harness to install the hook into.")
@click.option("--dry-run", is_flag=True, default=False,
              help="Show what would change without writing.")
def hook_install_cmd(target: str, dry_run: bool) -> None:
    """Install the Engram PreToolUse hook into an agent harness.

    Mirrors `engram mcp install`: idempotent JSON merge. Only touches the
    `hooks.PreToolUse` matcher entry for engram; other entries are left
    alone.

    After install, every `Bash` tool call in Claude Code is intercepted by
    `engram hook` and gated by blast_radius.
    """
    from engram.hook.installer import install_hook
    result = install_hook(target, dry_run=dry_run)
    if "error" in result:
        console.print(f"[red]{result['error']}[/red]")
        sys.exit(1)
    verb = "would " if dry_run else ""
    console.print(
        f"[green]{result['action']}[/green] ({verb}wrote): "
        f"{result['config_path']}"
    )
    console.print(f"  matcher: {result.get('matcher_summary', '?')}")
    if dry_run:
        console.print("\n[dim]Re-run without --dry-run to actually write.[/dim]")
    else:
        console.print(
            "\n[bold]Done.[/bold] Restart Claude Code so it picks up the hook.\n"
            "Undo with: [bold]engram hook-uninstall[/bold]"
        )


@cli.command(name="hook-uninstall")
@click.option("--target", default="claude-code", type=click.Choice(["claude-code"]),
              show_default=True)
def hook_uninstall_cmd(target: str) -> None:
    """Remove the Engram PreToolUse hook. Other hooks are left alone."""
    from engram.hook.installer import uninstall_hook
    result = uninstall_hook(target)
    if "error" in result:
        console.print(f"[red]{result['error']}[/red]")
        sys.exit(1)
    console.print(f"[green]{result['action']}[/green]: {result['config_path']}")


@cli.command()
def diagnose() -> None:
    """Quick diagnostic: where's the DB, what does it know, what's missing."""
    cfg = load_config()
    exists = cfg.db_path.exists()
    console.print(f"  Database:    {cfg.db_path}  ({'exists' if exists else 'not created yet'})",
                  soft_wrap=True)
    if not cfg.watch_paths:
        console.print("  Watch paths: none. Add one with `engram init --path DIR`.")
    for p in cfg.watch_paths:
        console.print(f"  Watch path:  {p}{'' if p.is_dir() else '  [red](missing)[/red]'}",
                      soft_wrap=True)
    if exists:
        from engram.graph import graph_stats
        conn = open_db(cfg)
        nonzero = {k: v for k, v in graph_stats(conn).items() if v}
        console.print(f"  Graph:       {nonzero or 'empty. Run `engram index`.'}")
        row = conn.execute("SELECT max(last_indexed) FROM project").fetchone()
        if row[0]:
            console.print(f"  Indexed:     {row[0]}")


@cli.command(name="import-cloud")
@click.option("--provider", type=click.Choice(["aws", "gcp", "azure"]),
              default="aws", show_default=True,
              help="Cloud provider to discover (aws, gcp, or azure).")
@click.option("--kinds", "-k", default=None,
              help="Comma-separated kinds, such as rds,s3,eks.  [default: all of the provider's]")
@click.option("--region", default=None,
              help="AWS or GCP region.  [default: the AWS CLI's region; every GCP region]")
@click.option("--profile", "--project", "--subscription", "profile", default=None,
              help="AWS profile, GCP project or Azure subscription.  [default: the CLI's own]")
def import_cloud(provider: str, kinds: str | None, region: str | None,
                 profile: str | None) -> None:
    """Discover click-ops cloud resources via the provider CLI.

    Closes the gap for resources that were created in the cloud console
    and never described in IaC. Engram never authenticates to your cloud;
    your `aws`, `gcloud` or `az` CLI does that with your existing credentials.
    Engram only parses the JSON output.

    One run covers one AWS account and region, one GCP project or one Azure
    subscription. Run it again for each. A repeated run also removes what no
    longer exists there. The exit code is 1 if nothing could be listed.

    Example:

        engram import-cloud --provider aws --kinds rds,s3,eks --region eu-west-1
    """
    from importlib import import_module

    from engram.ui import say

    module = import_module(f"engram.cloud.{provider}_import")
    kind_list = _kinds_option(kinds, module.SERVICES, lambda k: k if k in module.SERVICES else "")
    cfg = load_config()
    conn = open_db(cfg)

    say(f"Importing {provider.upper()} resources ({', '.join(kind_list)})")
    if region and provider == "azure":
        say(("warning", "yellow"), " --region has no effect here: az lists every region.")
    with console.status("Running the provider's CLI..."):
        if provider == "aws":
            stats = module.import_aws(conn, kinds=kind_list, region=region, profile=profile)
        elif provider == "gcp":
            stats = module.import_gcp(conn, kinds=kind_list, project=profile, region=region)
        else:
            stats = module.import_azure(conn, kinds=kind_list, subscription=profile)
    _finish_import(conn, stats, "Cloud Import Complete", {
        "aws": "check the account with `aws sts get-caller-identity`, and --region",
        "gcp": "check the account with `gcloud auth list`, and --project",
        "azure": "check the account with `az account show`, and --subscription",
    }[provider])


def _kinds_option(given: str | None, known, canonical) -> list[str]:
    """Parse --kinds. A typo stops the command instead of quietly importing less."""
    from engram.cloud.common import unknown_kind

    if given is None:
        return list(known)
    kinds = []
    for word in filter(None, (w.strip() for w in given.split(","))):
        kind = canonical(word) or canonical(word.lower())
        if not kind:
            raise click.BadParameter(f"{word}: {unknown_kind(word, known)}", param_hint="--kinds")
        kinds.append(kind)
    if not kinds:
        raise click.BadParameter("no kinds given.", param_hint="--kinds")
    return list(dict.fromkeys(kinds))


def _finish_import(conn, stats, title: str, advice: str) -> None:
    """Report an import, link what it found to the indexed code, and set the exit code."""
    from engram.inference.value_match import infer_value_matches
    from engram.ui import say

    if stats.scope:
        say(f"  From: {stats.scope}")
    for message in stats.warnings:
        say(("  warning ", "yellow"), message)
    for kind, reason in stats.errors:
        say(("  error ", "red"), f"{kind}: {reason}")
    if not stats.succeeded:
        say(("Nothing was imported.", "red"), " What earlier imports found is unchanged.")
        sys.exit(1)

    table = Table(title=title, border_style="green", show_header=False)
    table.add_column("Kind", style="bold")
    table.add_column("Discovered", justify="right")
    for kind, count in sorted(stats.per_kind.items(), key=lambda x: -x[1]):
        if count:
            table.add_row(kind, str(count))
    table.add_row("", "")
    table.add_row("Total inserted", str(stats.inserted))
    if stats.removed:
        table.add_row("Removed, no longer there", str(stats.removed))
    console.print(table)
    if not stats.inserted:
        say(("No resources found.", "yellow"), f" If you expected some, {advice}.")
    links = infer_value_matches(conn)
    if links.edges_inferred:
        say(f"{links.edges_inferred} link(s) from files to cloud resources, {links.edges_new} new, "
            "by matching env-var values to endpoints, ARNs and names.")


@cli.command(name="import-cluster")
@click.option("--context", default=None,
              help="kubeconfig context name (default: current-context).")
@click.option("--namespace", "-n", default=None,
              help="Restrict to one namespace (default: all namespaces).")
@click.option("--kinds", "-k", default=None,
              help="Comma-separated kinds, such as Deployment,svc,ingresses.  [default: all 21]")
def import_cluster(context: str | None, namespace: str | None,
                   kinds: str | None) -> None:
    """Discover the live state of a Kubernetes cluster via kubectl.

    Resources discovered here merge naturally with resources extracted from
    YAML manifests — same (kind, name, namespace) tuple. Useful for clusters
    where some objects are kubectl-applied without source-of-truth manifests.

    A repeated run also removes what no longer exists. The exit code is 1 if
    nothing could be listed.

    Example:

        engram import-cluster --context prod --namespace api
    """
    from engram.cloud.kubectl_import import KINDS, canonical_kind
    from engram.cloud.kubectl_import import import_cluster as _import_cluster
    from engram.ui import say

    kind_list = _kinds_option(kinds, KINDS, canonical_kind)
    cfg = load_config()
    conn = open_db(cfg)
    say(f"Importing live Kubernetes objects (context: {context or 'current'}, "
        f"namespace: {namespace or 'all'})")
    with console.status("Running kubectl..."):
        stats = _import_cluster(conn, context=context, namespace=namespace, kinds=kind_list)
    _finish_import(conn, stats, "Cluster Import Complete",
                   "check `kubectl config current-context`, and --namespace")


@cli.group()
def mcp() -> None:
    """Manage the MCP-server install in Claude Code / Cursor / Cline / Codex."""


@mcp.command("install")
@click.option("--target", "-t",
              type=click.Choice(["claude-code", "cursor", "cline", "cline-cli", "codex", "all"]),
              required=True, help="Which client. 'all' means every client found on this machine.")
@click.option("--dry-run", is_flag=True, help="Show what would change without writing.")
def mcp_install(target: str, dry_run: bool) -> None:
    """Register engram as an MCP server for the given client."""
    from engram.install import install, install_all
    results = install_all(dry_run=dry_run) if target == "all" else [install(target, dry_run=dry_run)]
    colors = {"created": "green", "updated": "green", "skipped": "dim"}
    for r in results:
        if "error" in r:
            console.print(f"[red]error[/red]: {r['target']}: {r['error']}", soft_wrap=True)
            continue
        color = colors.get(r["action"], "yellow")
        mode = " (dry-run)" if r["dry_run"] else ""
        console.print(f"[{color}]{r['action']}[/{color}]{mode}: {r['target']} -> {r['config_path']}"
                      + (f"  ({r['note']})" if r.get("note") else ""), soft_wrap=True)
    if all(r.get("action") == "skipped" for r in results):
        console.print("No supported client found. Name one to create its config: "
                      "engram mcp install --target claude-code")
    elif not dry_run and any(r.get("action") in ("created", "updated") for r in results):
        console.print("Restart the client so it picks up the server.")
    if any("error" in r for r in results):
        sys.exit(1)


@mcp.command("uninstall")
@click.option("--target", "-t",
              type=click.Choice(["claude-code", "cursor", "cline", "cline-cli", "codex"]),
              required=True)
def mcp_uninstall(target: str) -> None:
    """Remove engram's MCP entry from a client's config."""
    from engram.install import uninstall
    r = uninstall(target)
    if "error" in r:
        console.print(f"[red]error[/red]: {r['error']}")
        sys.exit(1)
    console.print(f"{r['action']}: {target} -> {r['config_path']}", soft_wrap=True)


def main() -> None:
    utf8_pipes()
    cli()


if __name__ == "__main__":
    main()
