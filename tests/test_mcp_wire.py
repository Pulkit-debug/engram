"""The server over real stdio, driven by the official client.

Launches `python -m engram.mcp_server` as a client would and calls every tool.
Works with mcp 1.x and 2.x, which name result fields differently, so results are
compared in their wire form.

Set ENGRAM_WRITE_WIRE_FIXTURE=1 to refresh tests/mcp_wire_smoke.json, the
transcript kept as an example.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from engram.config import Config
from engram.db import open_db
from engram.graph import (
    EdgeSpec, EntityRow, FileRow, ProjectRow, ResourceRow, entity_uid, resource_uid,
    upsert_edge, upsert_entity, upsert_file, upsert_project, upsert_resource,
)

pytestmark = pytest.mark.asyncio

_FIXTURE_PATH = Path(__file__).parent / "mcp_wire_smoke.json"
_TOOLS = ["blast_radius", "dependents_of", "forget", "infra_context", "infra_diff", "recall",
          "remember", "service_map", "trace_env_var", "verify_context"]


def _seed(data_dir: Path) -> None:
    """A production database, a service that uses it, and an env var with a password in it."""
    conn = open_db(Config(data_dir=data_dir))
    upsert_project(conn, ProjectRow(path="/r", name="r", project_type="terraform"))
    for path, tier in (("/r/prod/main.tf", "red"), ("/r/app/compose.yaml", "green")):
        upsert_file(conn, FileRow(path=path, project_path="/r", name=path.rsplit("/", 1)[-1],
                                  modified_at="2026-05-14T00:00:00+00:00", risk_tier=tier))
    db = resource_uid("tf:aws_db_instance", "datatalks_prod_db", "", "/r/prod/main.tf")
    api = resource_uid("compose:service", "api", "", "/r/app/compose.yaml")
    upsert_resource(conn, ResourceRow(uid=db, file_path="/r/prod/main.tf",
                                      kind="tf:aws_db_instance", name="datatalks_prod_db",
                                      environment="production", risk_tier="red"))
    upsert_resource(conn, ResourceRow(uid=api, file_path="/r/app/compose.yaml",
                                      kind="compose:service", name="api"))
    upsert_edge(conn, EdgeSpec("resource", api, "resource", db, "DEPENDS_ON"))
    for kind, value in (("env_var", "postgres://app:hunter2pass@db.prod:5432/app"), ("env_ref", "")):
        path = "/r/prod/main.tf" if value else "/r/app/compose.yaml"
        upsert_entity(conn, EntityRow(uid=entity_uid("DATABASE_URL", kind, path), file_path=path,
                                      name="DATABASE_URL", entity_type=kind, value=value))
    conn.close()


@pytest.fixture()
def env(tmp_path):
    """Environment for the server: its own HOME, so the user's config is never read."""
    _seed(tmp_path / "db")
    return {**os.environ, "HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home"),
            "ENGRAM_DATA_DIR": str(tmp_path / "db"),
            "PYTHONPATH": str(Path(__file__).parent.parent)}


@asynccontextmanager
async def _session(env, module=("-m", "engram.mcp_server")):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=sys.executable, args=list(module), env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


def _wire(message) -> dict:
    return message.model_dump(by_alias=True, mode="json", exclude_none=True)


async def _call(session, tool, **args):
    result = _wire(await session.call_tool(tool, args))
    assert len(result["content"]) == 1
    return json.loads(result["content"][0]["text"])


async def test_every_tool_answers_over_stdio(env):
    transcript = {"client": "engram mcp wire smoke", "transport": "stdio",
                  "server_command": "python -m engram.mcp_server"}

    async with _session(env) as session:
        tools = {t["name"]: t for t in _wire(await session.list_tools())["tools"]}
        transcript["list_tools"] = sorted(tools)
        assert sorted(tools) == _TOOLS

        async def call(tool, **args):
            transcript[f"{tool}_call"] = {"args": args, "response": await _call(session, tool, **args)}
            return transcript[f"{tool}_call"]["response"]

        blast = await call("blast_radius", operation="terraform destroy", target="datatalks_prod_db")
        assert (blast["action"], blast["risk_tier"], blast["environment"]) == ("block", "red", "production")
        assert [d["name"] for d in blast["dependents"]] == ["api"]

        context = await call("infra_context", target="prod/main.tf", token_budget=1000)
        assert [r["name"] for r in context["resources"]] == ["datatalks_prod_db"]

        trace = await call("trace_env_var", name="DATABASE_URL")
        assert trace["defined_in"][0]["value"] == "postgres://app:<redacted>@db.prod:5432/app"
        assert trace["referenced_in"][0]["file"] == "/r/app/compose.yaml"

        dependents = await call("dependents_of", target="datatalks_prod_db")
        assert dependents["dependents"] == [{
            "kind": "compose:service", "name": "api", "risk_tier": "green",
            "file": "/r/app/compose.yaml", "rel_type": "DEPENDS_ON"}]

        assert (await call("infra_diff", days=3650))["count"] == 2
        assert (await call("service_map", scope="all"))["adjacency"] == {"api": ["datatalks_prod_db"]}
        assert (await call("verify_context", file_path="/r/AGENTS.md"))["verified"] is False

        saved = await call("remember", content="Müller: 数据库 failover needs a manual step 🚨",
                           memory_type="runbook", service="datatalks_prod_db")
        found = await call("recall", query="failover müller")
        assert [m["content"] for m in found["memories"]] == ["Müller: 数据库 failover needs a manual step 🚨"]
        assert (await call("forget", memory_id=saved["id"]))["deleted"] is True
        assert (await call("recall", query="failover"))["count"] == 0

    if os.environ.get("ENGRAM_WRITE_WIRE_FIXTURE"):
        for name in ("remember_call", "recall_call"):
            transcript.pop(name)  # they hold timestamps
        _FIXTURE_PATH.write_text(json.dumps(transcript, indent=2, ensure_ascii=False) + "\n",
                                 encoding="utf-8")
    kept = json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))
    assert kept["list_tools"] == _TOOLS
    assert kept["dependents_of_call"] == transcript["dependents_of_call"]


async def test_tools_describe_themselves(env):
    async with _session(env) as session:
        tools = {t["name"]: t for t in _wire(await session.list_tools())["tools"]}
    for name, tool in tools.items():
        assert "outputSchema" not in tool  # it would make the client receive the JSON twice
        assert len(tool["description"]) < 1000
        assert all(p.get("description") for p in tool["inputSchema"].get("properties", {}).values())
        hints = tool["annotations"]
        assert hints["readOnlyHint"] is (name not in ("remember", "forget"))
        assert hints["destructiveHint"] is (name == "forget")
    assert tools["blast_radius"]["inputSchema"]["required"] == ["operation"]
    assert "runbook" in tools["remember"]["inputSchema"]["properties"]["memory_type"]["enum"]


async def test_fifty_calls_at_once(env):
    async with _session(env) as session:
        calls = []
        for i in range(10):
            calls += [_call(session, "blast_radius", operation="terraform destroy", target="datatalks_prod_db"),
                      _call(session, "infra_context", target="api"),
                      _call(session, "remember", content=f"note number {i}", service="api"),
                      _call(session, "recall", query="note"),
                      _call(session, "service_map")]
        answers = await asyncio.gather(*calls)
        assert not [a for a in answers if "error" in a]
        assert (await _call(session, "recall", query="note", limit=50))["count"] == 10


async def test_rejected_arguments_are_short_json(env):
    async with _session(env) as session:
        for tool, args in (("infra_context", {}), ("infra_context", {"target": "api", "token_budget": "lots"}),
                           ("infra_diff", {"days": 0}), ("infra_diff", {"days": 10**30}),
                           ("blast_radius", {"operation": ""}), ("blast_radius", {"target": "x"})):
            result = _wire(await session.call_tool(tool, args))
            text = result["content"][0]["text"]
            answer = json.loads(text)
            assert answer["error"] == "bad_arguments", (tool, args, text)
            assert len(text) < 600 and "Traceback" not in text
            if tool == "blast_radius":
                assert answer["action"] == "confirm"


async def test_running_server_sees_a_later_index_and_clear(env):
    data_dir = Path(env["ENGRAM_DATA_DIR"])
    async with _session(env) as session:
        assert (await _call(session, "infra_context", target="latecomer"))["found"] is False
        conn = open_db(Config(data_dir=data_dir))
        upsert_file(conn, FileRow(path="/r/late.tf", project_path="/r", name="late.tf",
                                  modified_at="2026-05-14T00:00:00+00:00"))
        upsert_resource(conn, ResourceRow(uid="late", file_path="/r/late.tf", kind="tf:null_resource",
                                          name="latecomer"))
        conn.close()
        assert (await _call(session, "infra_context", target="latecomer"))["found"] is True
        subprocess.run([sys.executable, "-m", "engram.cli", "clear", "--yes"], env=env, check=True,
                       capture_output=True)
        assert (await _call(session, "infra_context", target="latecomer"))["error"] == "not_indexed"


async def test_server_starts_with_a_broken_config_and_says_so(env, tmp_path):
    config = tmp_path / "home" / ".engram" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("watch_paths: [unclosed\n", encoding="utf-8")
    async with _session(env) as session:
        answer = await _call(session, "infra_context", target="api")
        assert answer["error"] == "bad_config" and "config.yaml" in answer["message"]
        blast = await _call(session, "blast_radius", operation="terraform destroy", target="prod-db")
        assert blast["action"] == "block" and "config.yaml" in blast["warning"]
        config.write_text("watch_paths: []\n", encoding="utf-8")
        assert (await _call(session, "infra_context", target="api"))["found"] is True


@pytest.mark.parametrize("command", [["-m", "engram.mcp_server"], ["-m", "engram.cli", "serve"]])
async def test_stdout_carries_nothing_but_json_rpc(env, command):
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "infra_context", "arguments": {"target": "api"}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "no_such_tool", "arguments": {}}},
    ]
    server = subprocess.Popen([sys.executable, *command], env=env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    seen = {}
    try:
        server.stdin.write("".join(json.dumps(r) + "\n" for r in requests).encode())
        server.stdin.flush()
        while len(seen) < 3:
            line = await asyncio.wait_for(asyncio.to_thread(server.stdout.readline), 20)
            assert line, server.stderr.read().decode()
            message = json.loads(line)
            assert message["jsonrpc"] == "2.0"
            seen[message["id"]] = message
    finally:
        server.stdin.close()
        rest = server.stdout.read()
        server.wait(10)
        server.stdout.close()
        server.stderr.close()
    assert rest == b""
    assert seen[1]["result"]["instructions"].startswith("Engram indexes")
    assert json.loads(seen[2]["result"]["content"][0]["text"])["found"] is True
