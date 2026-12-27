"""What each MCP tool answers, read the way an agent would read it."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path

import pytest

from engram import mcp_server as server
from engram.config import Config
from engram.db import open_db
from engram.graph import (
    EdgeSpec, EntityRow, FileRow, ProjectRow, entity_uid, resource_uid,
    upsert_edge, upsert_entity, upsert_file, upsert_project, upsert_technology, upsert_user_annotation,
)
from engram.output.codified import upsert_agents_md

COMPOSE, TF, K8S, APP, ENV = (
    "/work/shop/compose.yaml", "/work/shop/infra/prod/main.tf", "/work/shop/infra/prod/k8s/pay.yaml",
    "/work/shop/src/main.py", "/work/shop/.env.production")


class Graph:
    """A small shop: api -> db and cache in Compose, a prod database in Terraform,
    a prod Deployment that reads DATABASE_URL, and main.py that reads it too."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        upsert_project(conn, ProjectRow("/work/shop", "shop"))
        for path in (COMPOSE, TF, K8S, APP, ENV):
            self.file(path)
        self.api = self.resource("compose:service", "api", COMPOSE)
        self.db = self.resource("compose:service", "db", COMPOSE)
        self.cache = self.resource("compose:service", "cache", COMPOSE)
        self.tf_db = self.resource("tf:aws_db_instance", "orders", TF, env="production",
                                   properties={"engine": "postgres", "password": "hunter2pass"})
        self.pay = self.resource("k8s:Deployment", "payments", K8S, namespace="shop", env="production")
        self.edge(self.api, "resource", self.db, "DEPENDS_ON")
        self.edge(self.api, "resource", self.cache, "DEPENDS_ON")
        self.edge(self.api, "resource", "billing-chart", "DEPENDS_ON")  # not indexed: a bare name
        upsert_technology(conn, "postgres")
        self.edge(self.db, "technology", "postgres", "USES")
        url = self.entity("DATABASE_URL", "env_var", ENV, "postgres://app:hunter2pass@db.prod:5432/app")
        self.entity("API_TOKEN", "env_var", ENV, "tok_plain_secret_1")
        self.entity("DATABASE_URL", "env_ref", APP)
        self.edge(self.pay, "entity", url, "USES_ENV")

    def file(self, path, modified="2026-05-14T00:00:00+00:00"):
        upsert_file(self.conn, FileRow(path=path, project_path="/work/shop",
                                       name=path.rsplit("/", 1)[-1], modified_at=modified))

    def resource(self, kind, name, path, *, namespace="", env="", properties=None):
        uid = resource_uid(kind, name, namespace, path)
        tier = {"production": "red", "staging": "orange"}.get(env, "green")
        # Straight to SQL: these tests cover databases that already hold a secret.
        self.conn.execute("INSERT INTO resource VALUES (?, ?, ?, ?, ?, ?, ?, ?, '')", (
            uid, path, kind, name, namespace, env, tier, json.dumps(properties or {})))
        return uid

    def entity(self, name, kind, path, value=""):
        uid = entity_uid(name, kind, path)
        upsert_entity(self.conn, EntityRow(uid, path, name, kind))
        self.conn.execute("UPDATE entity SET value = ? WHERE uid = ?", (value, uid))
        return uid

    def edge(self, src, dst_kind, dst, rel, src_kind="resource"):
        upsert_edge(self.conn, EdgeSpec(src_kind, src, dst_kind, dst, rel))


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr("engram.config._USER_CONFIG_FILE", tmp_path / "config.yaml")
    monkeypatch.setenv("ENGRAM_DATA_DIR", str(tmp_path / "db"))
    monkeypatch.chdir(tmp_path)
    return tmp_path / "db"


@pytest.fixture()
def shop(data_dir):
    conn = open_db(Config(data_dir=data_dir))
    yield Graph(conn)
    conn.close()


def ask(tool, *args, **kw):
    return json.loads(getattr(server, tool)(*args, **kw))


def names(nodes):
    return sorted(n["name"] for n in nodes)


# --- targets --------------------------------------------------------------------

@pytest.mark.parametrize("target, expected", [
    ("payments", ["payments"]),
    ("deployment/payments", ["payments"]),
    ("deploy/payments", ["payments"]),
    ("k8s:Deployment payments", ["payments"]),
    ("deployment payments", ["payments"]),
    ("aws_db_instance.orders", ["orders"]),
    (TF, ["orders"]),
    ("infra/prod/main.tf", ["orders"]),
    ("./infra/prod/main.tf", ["orders"]),
    ("infra\\prod\\main.tf", ["orders"]),
    ("main.tf", ["orders"]),
    ("/work/shop/infra/prod", ["orders", "payments"]),
    ("infra/prod/", ["orders", "payments"]),
    (" payments ", ["payments"]),
])
def test_infra_context_accepts_every_way_to_name_a_thing(shop, target, expected):
    answer = ask("infra_context", target)
    assert answer["found"] and names(answer["resources"]) == expected


def test_relative_paths_are_relative_to_the_working_directory(shop, tmp_path):
    here = os.path.realpath(tmp_path)
    shop.file(f"{here}/deploy/main.tf")
    shop.resource("tf:null_resource", "local_one", f"{here}/deploy/main.tf")
    assert names(ask("infra_context", "deploy/main.tf")["resources"]) == ["local_one"]
    # A bare "." is where the server runs, not a question about an indexed repo.
    assert ask("infra_context", "deploy")["found"] is True


def test_a_file_without_resources_is_still_found(shop):
    answer = ask("infra_context", "src/main.py")
    assert answer["files"] == [APP]
    assert answer["env_vars"]["referenced"] == [{"name": "DATABASE_URL", "file": APP}]
    assert answer["env_vars"]["external_definitions"][0]["file"] == ENV


@pytest.mark.parametrize("target", ["%", "_", "a%", "pay_ents", "*", "'", '"; DROP TABLE x', "...", "🚨"])
def test_wildcards_and_junk_match_nothing(shop, target):
    for tool in ("infra_context", "dependents_of", "service_map"):
        assert ask(tool, target)["found"] is False


@pytest.mark.parametrize("target, closest", [
    ("paymnets", "payments"), ("payment", "payments"), ("deployment/paymets", "payments"),
    ("aws_db_instance.order", "orders"), ("DATABSE_URL", "DATABASE_URL"),
    ("wrong/dir/main.tf", TF), ("mian.tf", "main.tf"),
])
def test_not_found_offers_the_closest_names(shop, target, closest):
    for tool in ("infra_context", "dependents_of"):
        answer = ask(tool, target)
        assert answer["found"] is False
        assert closest in answer["closest"] and "engram index" in answer["hint"]
        assert "may still exist" in answer["message"]


# --- infra_context --------------------------------------------------------------

def test_infra_context_names_its_dependencies(shop):
    answer = ask("infra_context", "api")
    assert {(d["kind"], d["name"]) for d in answer["dependencies"]} == {
        ("compose:service", "db"), ("compose:service", "cache"), ("resource", "billing-chart")}
    assert next(d for d in answer["dependencies"] if d["name"] == "db")["file"] == COMPOSE


def test_infra_context_shows_user_annotations(shop):
    upsert_user_annotation(shop.conn, target_uid=shop.db, key="owner", value="platform")
    assert ask("infra_context", "db")["resources"][0]["annotations"] == {"owner": "platform"}


def test_infra_context_points_to_the_right_tool(shop):
    assert "dependents_of" in ask("infra_context", "postgres")["hint"]
    assert "trace_env_var" in ask("infra_context", "API_TOKEN")["hint"]


@pytest.mark.parametrize("budget", [-1, 0, 1, 150, 300, 700, 2000, 12_000, 10**30])
def test_infra_context_fits_its_budget(shop, budget):
    for i in range(400):
        shop.resource("k8s:ConfigMap", f"cm-{i}-数据", K8S, properties={"data": "x" * 200})
        shop.entity(f"VAR_{i}", "env_var", K8S, "value " * 10)
    text = server.infra_context("infra/prod", token_budget=budget)
    assert len(text.encode()) <= 4 * max(150, min(budget, 12_000))
    answer = json.loads(text)
    assert answer["found"] and answer["summary"]["resource_count"] == 402
    assert answer["omitted"]["resources"] + len(answer.get("resources", [])) == 402
    if budget >= 700:  # production is listed first, so it is cut last
        assert {"orders", "payments"} <= set(names(answer["resources"]))


# --- dependents_of --------------------------------------------------------------

def test_dependents_are_described_not_hashed(shop):
    answer = ask("dependents_of", "db")
    assert answer["dependents"] == [{"kind": "compose:service", "name": "api", "risk_tier": "green",
                                     "file": COMPOSE, "rel_type": "DEPENDS_ON"}]


def test_dependents_of_a_technology_include_what_needs_it_indirectly(shop):
    found = {d["name"]: d.get("via") for d in ask("dependents_of", "Postgres")["dependents"]}
    assert found == {"db": None, "api": "compose:service db"}


@pytest.mark.parametrize("target", ["DATABASE_URL", "$DATABASE_URL", "${DATABASE_URL}"])
def test_dependents_of_an_env_var(shop, target):
    assert names(ask("dependents_of", target)["dependents"]) == ["main.py", "payments"]


def test_dependents_of_a_file_are_the_things_outside_it(shop):
    answer = ask("dependents_of", ENV)
    assert [(d["name"], d["via"]) for d in answer["dependents"]] == [("payments", "env var DATABASE_URL")]
    assert ask("dependents_of", "compose.yaml")["dependents"] == []  # api -> db stays inside it


def test_no_dependents_is_not_called_safe(shop):
    answer = ask("dependents_of", "orders")
    assert answer["dependent_count"] == 0 and "may still use it" in answer["note"]


def test_a_popular_target_stays_small_and_is_counted_honestly(shop):
    for i in range(1500):
        env = "production" if i == 1499 else ""
        uid = shop.resource("k8s:Deployment", f"svc-{i:04}", K8S, env=env)
        shop.edge(uid, "resource", shop.db, "DEPENDS_ON")
    text = server.dependents_of("db")
    answer = json.loads(text)
    assert len(text) <= 20_000
    assert answer["dependent_count"] == 1501
    assert len(answer["dependents"]) + answer["omitted"]["dependents"] == 1501
    assert answer["dependents"][0]["name"] == "svc-1499"


# --- secrets --------------------------------------------------------------------

def test_no_tool_returns_a_credential(shop):
    shop.conn.execute("INSERT INTO memory VALUES ('m', 'orders: password=hunter2pass', 'error', '', "
                      "'', '', '', '2026-01-01', '2026-01-01', 0, 1.0)")
    answers = [server.infra_context("/work/shop", token_budget=12_000), server.infra_context("orders"),
               server.trace_env_var("DATABASE_URL"), server.trace_env_var("API_TOKEN"),
               server.dependents_of("DATABASE_URL"), server.recall("orders"),
               server.blast_radius("terraform destroy", "orders")]
    for text in answers:
        assert "hunter2pass" not in text and "tok_plain_secret_1" not in text
    assert "postgres://app:<redacted>@db.prod:5432/app" in answers[2]
    assert json.loads(answers[6])["incident_refs"][0]["content"] == "orders: password=<redacted>"


# --- blast_radius ---------------------------------------------------------------

def test_blast_radius_on_a_whole_command(shop):
    answer = ask("blast_radius", "kubectl delete deployment payments -n shop")
    assert (answer["action"], answer["environment"]) == ("block", "production")
    assert names(answer["resolved_resources"]) == ["payments"]


def test_blast_radius_with_a_target_names_the_dependents(shop):
    answer = ask("blast_radius", "docker rm -f", "db")
    assert answer["action"] == "confirm"
    assert answer["dependents"][0]["name"] == "api" and answer["dependents"][0]["file"] == COMPOSE


def test_blast_radius_uses_cwd(shop):
    assert ask("blast_radius", "terraform destroy", cwd="/work/shop/infra/prod")["action"] == "block"
    without = ask("blast_radius", "terraform destroy")
    assert without["action"] == "confirm" and "cwd" in without["hint"]


def test_blast_radius_ignores_other_commands(shop):
    answer = ask("blast_radius", "ls -la && git status")
    assert answer["action"] == "proceed" and "infrastructure operation" in answer["reasons"][0]


def test_blast_radius_on_a_huge_target_stays_small(shop):
    root = Path("/work/huge").absolute()
    shop.file(str(root / "cm.yaml"))
    for i in range(2000):
        shop.resource("k8s:ConfigMap", f"cm-{i}", str(root / "cm.yaml"))
    text = server.blast_radius(f"rm -rf {root.as_posix()}")
    assert len(text) <= 20_000 and json.loads(text)["resource_count"] == 2000


# --- when there is nothing to answer from ---------------------------------------

READERS = [("infra_context", ["x"]), ("dependents_of", ["x"]), ("trace_env_var", ["X"]),
           ("service_map", []), ("infra_diff", [])]


@pytest.mark.parametrize("tool, args", READERS)
def test_missing_and_empty_databases_say_to_index(data_dir, tool, args):
    answer = ask(tool, *args)
    assert answer["error"] == "not_indexed" and "engram index" in answer["hint"]
    assert not data_dir.joinpath("engram.db").exists()
    open_db(Config(data_dir=data_dir)).close()
    assert ask(tool, *args)["error"] == "not_indexed"


def test_a_damaged_database_is_explained(data_dir):
    data_dir.mkdir()
    (data_dir / "engram.db").write_bytes(b"garbage" * 1000)
    for tool, args in READERS + [("recall", ["x"]), ("remember", ["x"]), ("forget", ["x"])]:
        answer = ask(tool, *args)
        assert answer["error"] == "database_corrupt" and "engram clear" in answer["message"]


def test_a_locked_database_is_explained(shop, monkeypatch):
    monkeypatch.setattr("engram.db.BUSY_TIMEOUT_S", 0.1)
    shop.conn.execute("BEGIN IMMEDIATE")
    assert ask("remember", "x")["error"] == "database_busy"
    assert ask("infra_context", "api")["found"] is True  # reading goes on
    shop.conn.execute("ROLLBACK")


@pytest.mark.parametrize("state", ["missing", "empty", "damaged"])
def test_blast_radius_without_a_graph_never_waves_a_change_through(data_dir, state):
    if state != "missing":
        open_db(Config(data_dir=data_dir)).close()
    if state == "damaged":
        (data_dir / "engram.db").write_bytes(b"garbage" * 1000)
    for command, action in (("terraform destroy -target=aws_db_instance.prod_db", "block"),
                            ("kubectl delete deploy api", "confirm"), ("kubectl apply -f api.yaml", "confirm")):
        answer = ask("blast_radius", command)
        assert answer["action"] == action, (command, answer)
        assert "dependents are unknown" in answer["warning"]


def test_an_unexpected_failure_is_not_a_go_ahead(shop, monkeypatch):
    monkeypatch.setattr("engram.mcp_tools.assessment.assess_command", lambda *a, **k: 1 / 0)
    text = server.blast_radius("terraform destroy")
    answer = json.loads(text)
    assert answer["error"] == "internal_error" and answer["action"] == "confirm"
    assert "ZeroDivision" not in text and "Traceback" not in text


@pytest.mark.parametrize("tool", ["infra_context", "dependents_of", "trace_env_var", "blast_radius"])
def test_bad_strings(shop, tool):
    assert ask(tool, "")["error"] == "bad_arguments"
    assert ask(tool, "x" * 30_000)["error"] == "bad_arguments"
    server_text = getattr(server, tool)("a\ud800b\0c")
    server_text.encode("utf-8")  # a lone surrogate would kill the stdio stream


# --- the rest -------------------------------------------------------------------

def test_trace_env_var(shop):
    answer = ask("trace_env_var", "$database_url")
    assert answer["var_name"] == "DATABASE_URL"
    assert [r["file"] for r in answer["referenced_in"]] == [APP]
    assert "no indexed code reads it" in ask("trace_env_var", "API_TOKEN")["note"]
    assert ask("trace_env_var", "DATABSE_URL")["closest"] == ["DATABASE_URL"]


@pytest.mark.parametrize("days", [0, -1, 3651, 10**30])
def test_infra_diff_rejects_impossible_windows(shop, days):
    answer = ask("infra_diff", days)
    assert answer["error"] == "bad_arguments" and "3650" in answer["message"]


def test_infra_diff_counts_what_it_does_not_show(shop):
    for i in range(700):
        shop.file(f"/work/shop/f{i}.tf", modified="2099-01-01T00:00:00+00:00")
    text = server.infra_diff(1)
    answer = json.loads(text)
    assert len(text) <= 20_000 and answer["count"] == 700 and answer["indexed_at"]
    assert len(answer["files"]) + answer["omitted"]["files"] == 700


def test_service_map_shows_edges_to_things_not_indexed(shop):
    answer = ask("service_map")
    assert answer["adjacency"] == {"api": ["billing-chart", "cache", "db"]}
    assert answer["nodes"]["billing-chart"] == {"indexed": False}
    assert answer["unconnected_count"] == 2  # orders and payments


@pytest.mark.parametrize("scope, expected", [
    ("cache", ["api", "cache"]), ("orders", ["orders"]), ("aws_db_instance.orders", ["orders"]),
    ("", ["api", "billing-chart", "cache", "db"])])
def test_service_map_scope(shop, scope, expected):
    assert sorted(ask("service_map", scope)["nodes"]) == expected


def test_service_map_stays_small_and_keeps_production(shop):
    previous = shop.api
    for i in range(3000):
        uid = shop.resource("k8s:Deployment", f"service-number-{i}", K8S,
                            env="production" if i == 2500 else "")
        shop.edge(previous, "resource", uid, "DEPENDS_ON")
        previous = uid
    text = server.service_map()
    answer = json.loads(text)
    assert len(text) <= 20_000
    assert "service-number-2500" in answer["nodes"]
    assert answer["node_count"] + answer["omitted"]["nodes"] == 3004


def test_mermaid_ids_do_not_collide_and_labels_are_escaped(shop):
    for name in ("a-b", "a_b", "a.b", "a_b_2", 'say "hi" <b>#1</b>', "line\nbreak", "数据"):
        shop.edge(shop.api, "resource", shop.resource("k8s:Service", name, K8S), "DEPENDS_ON")
    source = ask("service_map", "api")["mermaid"]
    nodes = dict(re.findall(r'^    (n_\w*)\["(.*?)"\]', source, re.M))
    assert len(nodes) == len(set(nodes.values())) == 11
    assert {"a-b", "a_b", "line break", "数据"} <= set(nodes.values())
    assert "say #quot;hi#quot; #lt;b#gt;#35;1#lt;/b#gt;" in nodes.values()


@pytest.fixture()
def emitted(shop, tmp_path, monkeypatch):
    """A repo whose AGENTS.md Engram has just written. The server runs in that repo."""
    repo = tmp_path / "repo"
    repo.mkdir()
    repo = repo.resolve()
    monkeypatch.chdir(repo)
    shop.file(f"{repo}/main.tf")
    shop.resource("tf:aws_db_instance", "ledger", f"{repo}/main.tf", env="production")
    upsert_agents_md(shop.conn, Config(data_dir=tmp_path / "db"), repo / "AGENTS.md")
    return repo / "AGENTS.md"


def test_verify_context_verified(shop, emitted):
    for spelling in (str(emitted), "AGENTS.md", "./AGENTS.md", "../repo/AGENTS.md"):
        answer = ask("verify_context", spelling)
        assert (answer["verified"], answer["status"], answer["up_to_date"]) == (True, "verified", True), spelling

    shop.resource("tf:aws_db_instance", "newcomer", f"{emitted.parent}/main.tf", env="production")
    answer = ask("verify_context", "AGENTS.md")
    assert (answer["verified"], answer["up_to_date"]) == (True, False) and "emit-agents-md" in answer["hint"]


def test_verify_context_when_the_repo_is_no_longer_indexed(shop, emitted):
    shop.conn.execute("DELETE FROM file WHERE path LIKE ?", (f"{emitted.parent}/%",))
    answer = ask("verify_context", "AGENTS.md")
    assert (answer["verified"], answer["up_to_date"]) == (True, False)


@pytest.mark.parametrize("damage", [
    lambda text: text.replace("ledger", "scratch"),
    lambda text: "# no section any more\n",
    lambda text: text.replace("engram:end", "engram:gone"),
])
def test_verify_context_tampered(emitted, damage):
    emitted.write_text(damage(emitted.read_text(encoding="utf-8")), encoding="utf-8")
    answer = ask("verify_context", "AGENTS.md")
    assert (answer["verified"], answer["status"]) == (False, "tampered") and "reviewed" in answer["hint"]


def test_verify_context_tampered_with_bytes_that_are_not_text(emitted):
    emitted.write_bytes(emitted.read_bytes() + b"\xff\xfe")
    answer = ask("verify_context", "AGENTS.md")
    assert answer["status"] == "tampered" and "error" not in answer


def test_verify_context_unverifiable(emitted, monkeypatch):
    (emitted.parent / "CLAUDE.md").write_text("# hand written\n", encoding="utf-8")
    assert ask("verify_context", "CLAUDE.md")["status"] == "unverifiable"
    monkeypatch.setenv("ENGRAM_SIGNING_KEY", "another key")
    answer = ask("verify_context", "AGENTS.md")
    assert (answer["verified"], answer["status"]) == (False, "unverifiable") and "key" in answer["message"]
    emitted.unlink()
    assert ask("verify_context", "AGENTS.md")["status"] == "unverifiable"


@pytest.mark.parametrize("recorded", ["AGENTS.md", "./AGENTS.md", None])
def test_verify_context_after_an_upgrade_is_not_a_tamper_alarm(shop, emitted, recorded):
    """0.4 recorded the path as typed, and a bare 32-digit signature."""
    shop.conn.execute("UPDATE emission SET path = ?, signature = ?", (recorded or str(emitted), "ab" * 16))
    answer = ask("verify_context", str(emitted))
    assert answer["status"] == "unverifiable" and "older version" in answer["message"]
    assert "emit-agents-md" in answer["message"] and answer["emitted_at"]
    other = emitted.parent / "CLAUDE.md"
    other.write_text("# hand written\n", encoding="utf-8")
    assert "older version" not in ask("verify_context", str(other))["message"]
