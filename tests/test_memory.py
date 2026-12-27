"""remember / recall / forget, called the way the MCP server calls them."""

from __future__ import annotations

import json

import pytest

from engram import mcp_server as server
from engram.config import Config
from engram.db import open_db


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr("engram.config._USER_CONFIG_FILE", tmp_path / "none.yaml")
    monkeypatch.setenv("ENGRAM_DATA_DIR", str(tmp_path / "db"))
    return tmp_path / "db"


def remember(content, **kw):
    return json.loads(server.remember(content, **kw))


def recall(query="", **kw):
    return json.loads(server.recall(query, **kw))


def contents(query="", **kw):
    return [m["content"] for m in recall(query, **kw)["memories"]]


def test_word_order_and_word_forms_do_not_matter():
    remember("prod postgres hit a connection timeout")
    remember("the redis cache is flushed on every deployment")
    for query in ("postgres timeout prod", "timeouts in PROD postgres?", "what about the postgres timeout"):
        assert contents(query) == ["prod postgres hit a connection timeout"], query
    assert contents("deploy redis") == ["the redis cache is flushed on every deployment"]


def test_more_matching_words_rank_higher():
    remember("postgres upgrade planned")
    remember("postgres timeout in prod, raise max_connections")
    remember("prod uses eu-west-1")
    assert contents("postgres timeout prod")[0].startswith("postgres timeout in prod")
    assert len(contents("postgres timeout prod")) == 3


@pytest.mark.parametrize("query", [
    'postgres AND', 'NOT postgres', '"postgres', "postgres'", "postgres*", "(postgres", "postgres)",
    "postgres; DROP TABLE memory", "content:postgres", "^postgres", "postgres NEAR(", "-postgres",
    "postgres\\", "{postgres}", "postgres %", "p\u0000ostgres", "\ud800 postgres", "postgres " * 100,
])
def test_no_query_syntax_can_break_recall(query):
    remember("postgres is slow")
    assert contents(query) == ["postgres is slow"]


@pytest.mark.parametrize("query", ["%", "_", "100%", "a_c", "***", '""', "()", "🚨"])
def test_wildcards_match_only_themselves(query):
    remember("nothing special here")
    assert contents(query) == []


def test_identifiers_unicode_and_text_without_spaces():
    remember("set DATABASE_URL in values-prod.yaml")
    remember("Müller owns the gateway")
    remember("数据库连接超时 after failover")
    remember("page on-call 🚨")
    assert contents("DATABASE_URL") == ["set DATABASE_URL in values-prod.yaml"]
    assert contents("values-prod.yaml") == ["set DATABASE_URL in values-prod.yaml"]
    assert contents("muller") == ["Müller owns the gateway"]
    assert contents("连接超时") == ["数据库连接超时 after failover"]
    assert contents("🚨") == ["page on-call 🚨"]


def test_an_empty_query_lists_the_newest_first():
    for i in range(12):
        remember(f"note {i}")
    assert contents() == [f"note {i}" for i in range(11, 1, -1)]
    assert recall()["more"] == 2


@pytest.mark.parametrize("limit, expected", [(3, 3), (0, 10), (-1, 10), (10**30, 50), (50, 50)])
def test_limits_are_safe(limit, expected):
    for i in range(60):
        remember(f"note {i}")
    assert len(contents("note", limit=limit)) == expected


def test_service_scope():
    remember("timeout is 30s", service="payments")
    remember("timeout is 5s", service="search")
    assert contents("timeout", service="payments") == ["timeout is 30s"]
    assert contents("timeout", service="Payments") == ["timeout is 30s"]
    assert contents("", service="search") == ["timeout is 5s"]
    nothing = recall("timeout", service="billing")
    assert nothing["count"] == 0 and "2 memory(s) match without the service filter" in nothing["note"]
    # The service name itself is searchable.
    assert contents("payments") == ["timeout is 30s"]


def test_long_memories_that_start_the_same_are_kept_apart():
    start = "Runbook for failing over the primary database. " * 6
    assert remember(start + "Step one.")["id"] != remember(start + "Step two.")["id"]
    assert len(contents("runbook")) == 2


def test_storing_the_same_thing_twice_keeps_one():
    first, second = remember("use blue-green"), remember("use blue-green")
    assert first["id"] == second["id"] and "already" in second["note"]
    assert remember("use blue-green", service="api")["id"] != first["id"]
    assert recall("blue-green")["count"] == 2


def test_credentials_are_redacted_before_storing(data_dir):
    result = remember("connect with postgres://admin:s3cretpw@db.prod/app, password=hunter2pass")
    assert "redacted" in result
    assert contents("connect") == ["connect with postgres://admin:<redacted>@db.prod/app, password=<redacted>"]
    assert not [p for p in data_dir.iterdir() if b"s3cretpw" in p.read_bytes()]


def test_credentials_stored_by_an_older_version_are_redacted_on_the_way_out(data_dir):
    remember("placeholder")
    conn = open_db(Config(data_dir=data_dir))
    conn.execute("UPDATE memory SET content = 'use password=hunter2pass'")
    conn.close()
    assert contents("password") == ["use password=<redacted>"]


def test_bad_arguments_store_nothing():
    assert remember("")["error"] == "bad_arguments"
    assert remember("x" * 20_000)["error"] == "bad_arguments"
    wrong = remember("x", memory_type="note")
    assert wrong["error"] == "bad_arguments" and "runbook" in wrong["message"]
    assert recall()["note"] == "No memories are stored yet."


def test_long_memories_do_not_flood_the_answer():
    for i in range(20):
        remember(f"runbook {i} " + "step " * 1500)
    answer = server.recall("runbook", limit=20)
    assert len(answer) < 25_000
    data = json.loads(answer)
    assert data["count"] >= 1 and data["count"] + data["more"] == 20


def test_forget_removes_it_from_the_index_too(data_dir):
    memory_id = remember("the zanzibar cluster is retired")["id"]
    assert json.loads(server.forget(memory_id)) == {"id": memory_id, "deleted": True}
    assert contents("zanzibar") == []
    assert json.loads(server.forget(memory_id))["deleted"] is False
    conn = open_db(Config(data_dir=data_dir))
    assert conn.execute("SELECT count(*) FROM memory_fts").fetchone()[0] == 0


def test_the_index_follows_direct_changes_and_vacuum(data_dir):
    for i in range(5):
        remember(f"note {i}")
    conn = open_db(Config(data_dir=data_dir))
    conn.execute("DELETE FROM memory WHERE content IN ('note 0', 'note 2')")
    conn.execute("UPDATE memory SET content = 'changed text' WHERE content = 'note 1'")
    conn.execute("VACUUM")
    conn.close()
    assert contents("changed") == ["changed text"]
    assert sorted(contents("note")) == ["note 3", "note 4"]
