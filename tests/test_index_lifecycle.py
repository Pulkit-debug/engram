"""What happens to the graph over many runs: edits, deletions, moves, failures."""

import base64
import json
import os
import random
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

import engram.crawler as crawler
from engram.config import Config
from engram.crawler import index_paths
from engram.db import open_db
from engram.graph import FileRow, ProjectRow, ResourceRow, upsert_file, upsert_project, upsert_resource

posix_only = pytest.mark.skipif(os.name != "posix", reason="needs POSIX permissions and symlinks")


@pytest.fixture
def work(tmp_path):
    path = tmp_path / "work"
    path.mkdir()
    return path


def write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def names(conn, kind: str = "%") -> list[str]:
    return sorted(r[0] for r in conn.execute("SELECT name FROM resource WHERE kind LIKE ?", (kind,)))


def snapshot(conn) -> dict[str, list]:
    """The whole graph, without row ids and timestamps."""
    queries = {
        "project": "SELECT path, name, project_type FROM project",
        "file": "SELECT path, project_path, name, size_bytes, content_hash, risk_tier FROM file",
        "resource": "SELECT uid, file_path, kind, name, namespace, environment, risk_tier, properties, "
                    "context_snippet FROM resource",
        "entity": "SELECT uid, file_path, name, entity_type, value, context_snippet FROM entity",
        "edge": "SELECT src_kind, src_id, dst_kind, dst_id, rel_type, properties FROM edge",
        "technology": "SELECT name FROM technology",
    }
    return {table: sorted(tuple(r) for r in conn.execute(sql)) for table, sql in queries.items()}


def dangling(conn) -> int:
    return conn.execute(
        "SELECT (SELECT count(*) FROM edge WHERE src_kind = 'resource' AND src_id NOT IN (SELECT uid FROM resource))"
        "+ (SELECT count(*) FROM edge WHERE dst_kind = 'resource' AND dst_id NOT IN (SELECT uid FROM resource))"
        "+ (SELECT count(*) FROM edge WHERE dst_kind = 'entity' AND dst_id NOT IN (SELECT uid FROM entity))"
        "+ (SELECT count(*) FROM edge WHERE src_kind = 'file' AND src_id NOT IN (SELECT path FROM file))"
        "+ (SELECT count(*) FROM edge WHERE dst_kind = 'file' AND dst_id NOT IN (SELECT path FROM file))"
        "+ (SELECT count(*) FROM edge WHERE dst_kind = 'technology' AND dst_id NOT IN (SELECT name FROM technology))"
    ).fetchone()[0]


# ---------------------------------------------------------------------------
# Deleted and changed files.
# ---------------------------------------------------------------------------

def test_deleted_file_leaves_the_graph(tmp_db, tmp_cfg, work):
    write(work, {"db.tf": 'resource "aws_db_instance" "db" {}\n',
                 "api.tf": 'resource "aws_ecs_service" "api" {\n  x = aws_db_instance.db.id\n}\n'})
    index_paths(tmp_db, tmp_cfg, paths=[work])
    (work / "db.tf").unlink()
    stats = index_paths(tmp_db, tmp_cfg, paths=[work])
    assert stats.files_pruned == 1
    assert names(tmp_db) == ["api"]
    assert dangling(tmp_db) == 0
    assert tmp_db.execute("SELECT count(*) FROM edge WHERE rel_type = 'DEPENDS_ON' "
                          "AND dst_kind = 'resource'").fetchone()[0] == 0


def test_removed_dependency_is_forgotten_and_a_restored_target_is_found(tmp_db, tmp_cfg, work):
    def targets():
        return [r[0] for r in tmp_db.execute(
            "SELECT r.name FROM edge e JOIN resource r ON r.uid = e.dst_id WHERE e.rel_type = 'DEPENDS_ON'")]
    write(work, {"c.yaml": "", "compose.yaml": "services: {api: {image: x, depends_on: [db]}, db: {image: y}}\n"})
    index_paths(tmp_db, tmp_cfg, paths=[work])
    assert targets() == ["db"]
    write(work, {"compose.yaml": "services: {api: {image: x}, db: {image: y}}\n"})
    index_paths(tmp_db, tmp_cfg, paths=[work])
    assert targets() == []

    # The file with the reference is not touched when its target comes back.
    write(work, {"app.tf": 'resource "aws_ecs_service" "s" {\n  x = aws_eip.e.id\n}\n'})
    index_paths(tmp_db, tmp_cfg, paths=[work])
    write(work, {"eip.tf": 'resource "aws_eip" "e" {}\n'})
    index_paths(tmp_db, tmp_cfg, paths=[work])
    assert targets() == ["e"]


@pytest.mark.parametrize("change", ["", "\0binary\0", "x" * 600_000], ids=["empty", "binary", "too large"])
def test_file_that_can_no_longer_be_indexed_is_pruned(tmp_db, tmp_cfg, work, change):
    write(work, {"db.tf": 'resource "aws_db_instance" "db" {}\n', "keep.tf": 'resource "aws_eip" "e" {}\n'})
    index_paths(tmp_db, tmp_cfg, paths=[work])
    write(work, {"db.tf": change})
    index_paths(tmp_db, tmp_cfg, paths=[work])
    assert names(tmp_db) == ["e"]


def test_only_the_indexed_root_is_pruned(tmp_db, tmp_cfg, work):
    write(work, {"a/x.tf": 'resource "aws_eip" "a" {}\n', "ab/x.tf": 'resource "aws_eip" "b" {}\n'})
    index_paths(tmp_db, tmp_cfg, paths=[work / "a", work / "ab"])
    (work / "a/x.tf").rename(work / "a/y.tf")
    (work / "ab/x.tf").unlink()
    index_paths(tmp_db, tmp_cfg, paths=[work / "a"])
    assert names(tmp_db) == ["a", "b"]


def test_missing_or_unmounted_root_prunes_nothing(tmp_db, tmp_cfg, work):
    write(work, {"disk/x.tf": 'resource "aws_eip" "a" {}\n'})
    index_paths(tmp_db, tmp_cfg, paths=[work / "disk"])
    (work / "disk").rename(work / "away")
    stats = index_paths(tmp_db, tmp_cfg, paths=[work / "disk"])
    assert stats.warnings and names(tmp_db) == ["a"]
    (work / "disk").mkdir()                     # an empty mount point
    stats = index_paths(tmp_db, tmp_cfg, paths=[work / "disk"])
    assert stats.warnings and stats.files_pruned == 0 and names(tmp_db) == ["a"]


@posix_only
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root can read everything")
@pytest.mark.parametrize("target", ["sub", "sub/x.tf"])
def test_unreadable_path_prunes_nothing(tmp_db, tmp_cfg, work, target):
    write(work, {"sub/x.tf": 'resource "aws_eip" "a" {}\n', "y.tf": 'resource "aws_eip" "b" {}\n'})
    index_paths(tmp_db, tmp_cfg, paths=[work])
    mode = (work / target).stat().st_mode
    (work / target).chmod(0)
    try:
        stats = index_paths(tmp_db, tmp_cfg, paths=[work], force=True)
    finally:
        (work / target).chmod(mode)
    assert stats.warnings and stats.files_pruned == 0
    assert names(tmp_db) == ["a", "b"]


def test_imported_cloud_resources_are_never_pruned(tmp_db, tmp_cfg, work):
    for path in ("aws://123/us-east-1", "kube://prod/shop"):
        upsert_project(tmp_db, ProjectRow(path=path, name=path))
        upsert_file(tmp_db, FileRow(path=path, project_path=path, name=path))
        upsert_resource(tmp_db, ResourceRow(uid=path, file_path=path, kind="aws:rds", name=path,
                                            environment="production", risk_tier="red"))
    write(work, {"x.tf": 'resource "aws_eip" "a" {}\n'})
    index_paths(tmp_db, tmp_cfg, paths=[work], force=True)
    (work / "x.tf").unlink()
    write(work, {"y.tf": 'resource "aws_eip" "b" {}\n'})
    index_paths(tmp_db, tmp_cfg, paths=[work])
    rows = tmp_db.execute("SELECT name, risk_tier FROM resource ORDER BY name").fetchall()
    assert [tuple(r) for r in rows] == [
        ("aws://123/us-east-1", "red"), ("b", "green"), ("kube://prod/shop", "red")]
    assert tmp_db.execute("SELECT count(*) FROM project WHERE path LIKE '%://%'").fetchone()[0] == 2


def test_failing_extractor_keeps_the_old_facts_and_retries(tmp_db, tmp_cfg, work, monkeypatch):
    from engram.extractors.terraform_ext import TerraformExtractor
    write(work, {"db.tf": 'resource "aws_db_instance" "db" {}\n', "e.tf": 'resource "aws_eip" "e" {}\n'})
    index_paths(tmp_db, tmp_cfg, paths=[work])
    real = TerraformExtractor.extract

    def broken(self, path, content):
        if path.name == "db.tf":
            raise RuntimeError("boom")
        return real(self, path, content)
    write(work, {"db.tf": 'resource "aws_db_instance" "db2" {}\n', "e.tf": 'resource "aws_eip" "e2" {}\n'})
    monkeypatch.setattr(TerraformExtractor, "extract", broken)
    assert index_paths(tmp_db, tmp_cfg, paths=[work]).files_failed == 1
    assert names(tmp_db) == ["db", "e2"]
    monkeypatch.undo()
    assert index_paths(tmp_db, tmp_cfg, paths=[work]).files_indexed == 1
    assert names(tmp_db) == ["db2", "e2"]


# ---------------------------------------------------------------------------
# Roots and links.
# ---------------------------------------------------------------------------

def test_relative_overlapping_and_repeated_roots_index_each_file_once(tmp_db, tmp_cfg, work, monkeypatch):
    write(work, {"repo/infra/x.tf": 'resource "aws_eip" "a" {}\n'})
    monkeypatch.chdir(work / "repo")
    index_paths(tmp_db, tmp_cfg, paths=[Path("infra")])
    index_paths(tmp_db, tmp_cfg, paths=[Path(".")])
    index_paths(tmp_db, tmp_cfg, paths=[Path("infra/.."), work / "repo", work / "repo/infra"])
    paths = [r[0] for r in tmp_db.execute("SELECT path FROM file")]
    assert paths == [str((work / "repo/infra/x.tf").resolve())]


def test_order_of_roots_does_not_change_the_graph(tmp_cfg, tmp_path, work):
    write(work, {"prod/net/x.tf": 'resource "aws_eip" "a" {}\n'})
    seen = []
    for i, order in enumerate((["prod", "prod/net"], ["prod/net", "prod"])):
        conn = open_db(Config(data_dir=tmp_path / f"d{i}", log_dir=tmp_path))
        for root in order:
            index_paths(conn, tmp_cfg, paths=[work / root])
        seen.append(snapshot(conn))
        conn.close()
    assert seen[0] == seen[1]
    assert seen[0]["resource"][0][6] == "red"


@pytest.mark.skipif(sys.platform == "linux", reason="needs a case-insensitive filesystem")
def test_root_in_another_case_is_the_same_directory(tmp_db, tmp_cfg, work):
    write(work, {"Infra/x.tf": 'resource "aws_eip" "a" {}\n'})
    if not (work / "infra").exists():
        pytest.skip("case-sensitive filesystem")
    for root in ("Infra", "infra"):
        index_paths(tmp_db, tmp_cfg, paths=[work / root])
    assert names(tmp_db) == ["a"]


@posix_only
def test_symlinks_neither_loop_nor_duplicate(tmp_db, tmp_cfg, work):
    write(work, {"repo/a/x.yaml": "services: {}\n", "repo/a/compose.yaml": "services: {db: {image: x}}\n",
                 "outside/shared.env": "A=1\n", "outside/dir/y.tf": 'resource "aws_eip" "y" {}\n'})
    repo = work / "repo"
    (repo / "loop").symlink_to(repo)
    (repo / "compose.yaml").symlink_to(repo / "a/compose.yaml")
    (repo / "broken.tf").symlink_to(work / "nowhere.tf")
    (repo / "shared.env").symlink_to(work / "outside/shared.env")
    (repo / "dir").symlink_to(work / "outside/dir")
    (work / "link").symlink_to(repo)
    for root in (work / "link", repo):
        stats = index_paths(tmp_db, tmp_cfg, paths=[root])
    assert names(tmp_db, "compose:%") == ["db"]
    assert names(tmp_db, "env:%") == ["shared.env"]
    assert names(tmp_db, "tf:%") == []
    assert any("outside" in w for w in stats.warnings)      # and the user is told


@posix_only
def test_terraform_file_linked_into_two_modules_belongs_to_both(tmp_db, tmp_cfg, work):
    write(work, {"common/provider.tf": 'resource "aws_eip" "shared" {}\n',
                 "a/main.tf": 'resource "aws_ecs_service" "a" {\n  x = aws_eip.shared.id\n}\n'})
    (work / "a/provider.tf").symlink_to(work / "common/provider.tf")
    index_paths(tmp_db, tmp_cfg, paths=[work])
    linked = tmp_db.execute("SELECT r.file_path FROM edge e JOIN resource r ON r.uid = e.dst_id "
                            "WHERE e.rel_type = 'DEPENDS_ON'").fetchall()
    assert [r[0] for r in linked] == [str(work.resolve() / "a/provider.tf")]


def test_rows_stored_under_a_relative_path_are_replaced(tmp_db, tmp_cfg, work, monkeypatch):
    """Older versions stored the path as typed. Annotations move to the new uid."""
    from engram.graph import resource_uid, upsert_user_annotation
    write(work, {"repo/x.tf": 'resource "aws_eip" "a" {}\n'})
    monkeypatch.chdir(work / "repo")
    upsert_file(tmp_db, FileRow(path="x.tf", project_path="", name="x.tf"))
    old = resource_uid("tf:aws_eip", "a", "", "x.tf")
    upsert_resource(tmp_db, ResourceRow(uid=old, file_path="x.tf", kind="tf:aws_eip", name="a"))
    upsert_user_annotation(tmp_db, target_uid=old, key="owner", value="ana")
    index_paths(tmp_db, tmp_cfg, paths=[Path(".")])
    assert [r[0] for r in tmp_db.execute("SELECT file_path FROM resource")] == [
        str((work / "repo/x.tf").resolve())]
    assert tmp_db.execute("SELECT count(*) FROM annotation_user a JOIN resource r "
                          "ON r.uid = a.target_uid").fetchone()[0] == 1


# ---------------------------------------------------------------------------
# Any sequence of edits gives the same graph as starting over.
# ---------------------------------------------------------------------------

_POOL: dict[str, list[str]] = {
    "infra/main.tf": [
        'resource "aws_ecs_service" "api" {\n  db = aws_db_instance.main.endpoint\n  x = local.q\n}\n',
        'resource "aws_ecs_service" "api" {\n  depends_on = [aws_db_instance.main]\n}\n'
        'module "m" {\n  source = "../modules/m"\n}\n',
        'resource "aws_ecs_service" "web" {\n  name = "web-${var.env}"\n  tags = { env = var.env }\n}\n'],
    "infra/rds.tf": ['resource "aws_db_instance" "main" {\n  identifier = "pay-${var.env}"\n}\n',
                     'resource "aws_db_instance" "main" {}\nresource "aws_sqs_queue" "q" {}\n'],
    "infra/locals.tf": ['locals {\n  q = aws_sqs_queue.q.arn\n}\nvariable "env" {\n  default = "dev"\n}\n',
                        'locals {\n  env = "staging"\n}\nvariable "env" {}\n'],
    "infra/terraform.tfvars": ['env = "prod"\n', 'env = "dev"\n'],
    "modules/m/main.tf": ['resource "aws_s3_bucket" "b" {\n  bucket = "logs"\n}\n'],
    "k8s/deploy.yaml": [
        "apiVersion: apps/v1\nkind: Deployment\nmetadata: {name: pay}\nspec:\n  template:\n"
        "    metadata: {labels: {app: pay}}\n    spec:\n      containers:\n"
        "        - image: acme/pay:1\n          envFrom: [{configMapRef: {name: cfg}}]\n"
        "          env: [{name: LEDGER_TTL, value: '5'}, {name: DB_URL, value: 'postgres://db:5432/x'}]\n",
        "apiVersion: apps/v1\nkind: Deployment\nmetadata: {name: pay, namespace: shop}\nspec:\n"
        "  template: {metadata: {labels: {app: other}}, spec: {containers: [{image: redis}]}}\n"],
    "k8s/service.yaml": ["apiVersion: v1\nkind: Service\nmetadata: {name: db}\nspec: {selector: {app: pay}}\n"],
    "k8s/config.yaml": ["apiVersion: v1\nkind: ConfigMap\nmetadata: {name: cfg}\ndata: {LEDGER_TTL: '6'}\n",
                        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: cfg, namespace: shop}\n"],
    "k8s/kustomization.yaml": ["namespace: shop\nresources: [deploy.yaml, service.yaml]\n",
                               "resources: [config.yaml, deploy.yaml]\n"],
    "overlays/prod/kustomization.yaml": ["namespace: shop-prod\nresources: [../../k8s]\n"],
    "chart/Chart.yaml": ["name: c\nversion: 1.0.0\n", "name: renamed\nversion: 1.0.0\n"],
    "chart/values.yaml": ["name: one\n", "name: two\nLEDGER_TTL: 3\n"],
    "chart/values-prod.yaml": ["name: p\n"],
    "chart/templates/cm.yaml": ["apiVersion: v1\nkind: ConfigMap\nmetadata: {name: '{{ .Values.name }}'}\n"],
    "docker-compose.yml": ["services: {api: {build: ./app, depends_on: [db]}, db: {image: postgres}}\n",
                           "services: {api: {image: a, env_file: app/.env}}\n"],
    "docker-compose.override.yml": ["services: {worker: {image: w, depends_on: [db]}}\n"],
    "app/Dockerfile": ["FROM node:20\nENV PORT=1\n"],
    "app/.env": ["LEDGER_TTL=1\nPORT=3\n"],
    "app/index.js": ["x(process.env.LEDGER_TTL, process.env.PORT)\n", "x(process.env.OTHER)\n"],
    "app/run.sh": ["source ./lib.sh\necho $LEDGER_TTL\n"],
    "app/lib.sh": ["export OTHER=1\n"],
    "broken.yaml": ["a: [1\n", "a: {{ x }}\n"],
}


@pytest.mark.parametrize("seed", range(12))
def test_incremental_indexing_equals_indexing_from_scratch(tmp_cfg, tmp_path, work, seed):
    rng = random.Random(seed)
    write(work, {"README.md": "x"})
    conn = open_db(Config(data_dir=tmp_path / "inc", log_dir=tmp_path))
    for step in range(12):
        for _ in range(rng.randint(1, 5)):
            name = rng.choice(sorted(_POOL))
            path = work / name
            action = rng.random()
            if path.exists() and action < 0.3:
                path.unlink()
            elif path.exists() and action < 0.4:
                path.write_text("")
            else:
                write(work, {name: rng.choice(_POOL[name])})
        index_paths(conn, tmp_cfg, paths=[work], force=rng.random() < 0.1)

        fresh = open_db(Config(data_dir=tmp_path / f"s{step}", log_dir=tmp_path))
        index_paths(fresh, tmp_cfg, paths=[work], force=True)
        got, want = snapshot(conn), snapshot(fresh)
        for table in want:
            assert got[table] == want[table], (seed, step, table)
        assert dangling(conn) == 0
        fresh.close()
        again = index_paths(conn, tmp_cfg, paths=[work])
        assert (again.files_indexed, again.edges_created) == (0, 0)
    conn.close()


def test_second_run_writes_nothing(tmp_db, tmp_cfg, work):
    write(work, {name: texts[0] for name, texts in _POOL.items()})
    index_paths(tmp_db, tmp_cfg, paths=[work])
    before = tmp_db.total_changes
    index_paths(tmp_db, tmp_cfg, paths=[work])
    # The value-match pass fills a temporary table; nothing else may be written.
    temporary = tmp_db.execute("SELECT count(*) FROM edge WHERE properties LIKE '%value_match%'").fetchone()[0]
    assert tmp_db.total_changes - before == temporary


def test_an_interrupted_run_is_repaired_by_the_next(tmp_db, tmp_cfg, tmp_path, work, monkeypatch):
    write(work, {name: texts[0] for name, texts in _POOL.items()})

    def killed(_conn):
        raise KeyboardInterrupt
    monkeypatch.setattr(crawler, "link", killed)
    with pytest.raises(KeyboardInterrupt):
        index_paths(tmp_db, tmp_cfg, paths=[work])
    monkeypatch.undo()
    index_paths(tmp_db, tmp_cfg, paths=[work])
    fresh = open_db(Config(data_dir=tmp_path / "fresh", log_dir=tmp_path))
    index_paths(fresh, tmp_cfg, paths=[work])
    assert snapshot(tmp_db) == snapshot(fresh)
    fresh.close()


# ---------------------------------------------------------------------------
# Secrets.
# ---------------------------------------------------------------------------

def test_no_planted_secret_reaches_the_database_file(tmp_cfg, tmp_path, work):
    # Assembled at run time so that this file contains nothing a scanner would flag.
    plant = {k: f"Zq{k}9xPlanted{i}Kv" for i, k in enumerate((
        "env", "quoted", "multi", "composelist", "composemap", "url", "k8sdata", "k8sstring", "podenv",
        "tfdefault", "tfvars", "tflocal", "tfattr", "helm", "dockerenv", "dockerarg", "jenkins", "make",
        "shell", "cfn", "generator", "json", "workflow", "sensitive", "label"))}
    encoded = base64.b64encode(plant["k8sdata"].encode()).decode()
    write(work, {
        ".env": f"API_TOKEN={plant['env']}\nexport DB_PASSWORD='{plant['quoted']}'\n"
                f'PRIVATE_KEY="-----BEGIN PRIVATE KEY-----\n{plant["multi"]}\n-----END PRIVATE KEY-----"\n',
        "compose.yaml": "services:\n  a:\n    image: x\n    environment:\n"
                        f"      - DB_PASSWORD={plant['composelist']}\n"
                        "  b:\n    image: x\n    environment:\n"
                        f"      SECRET_KEY: {plant['composemap']}\n"
                        f"      DATABASE_URL: postgres://u:{plant['url']}@db:5432/x\n",
        "secret.yaml": "apiVersion: v1\nkind: Secret\nmetadata: {name: s}\n"
                       f"data: {{password: {encoded}, PASSWORD: {encoded}}}\n"
                       f"stringData: {{innocent: {plant['k8sstring']}}}\n",
        "deploy.yaml": "apiVersion: apps/v1\nkind: Deployment\nmetadata: {name: d}\nspec:\n  template:\n    spec:\n"
                       f"      containers: [{{image: x, env: [{{name: API_KEY, value: {plant['podenv']}}}]}}]\n",
        "main.tf": f'variable "db_password" {{\n  default = "{plant["tfdefault"]}"\n}}\n'
                   f'variable "plain" {{\n  sensitive = true\n  default = "{plant["sensitive"]}"\n}}\n'
                   f'locals {{\n  api_token = "{plant["tflocal"]}"\n}}\n'
                   f'resource "aws_db_instance" "x" {{\n  password = "{plant["tfattr"]}"\n}}\n',
        "prod.tfvars": f'db_password = "{plant["tfvars"]}"\n',
        "chart/Chart.yaml": "name: c\n", "chart/values.yaml": f"auth:\n  password: {plant['helm']}\n",
        "Dockerfile": f"FROM x\nENV API_TOKEN={plant['dockerenv']}\nARG NPM_TOKEN={plant['dockerarg']}\n",
        "Jenkinsfile": f"pipeline {{\n environment {{\n  API_TOKEN = '{plant['jenkins']}'\n }}\n}}\n",
        "Makefile": f"DB_PASSWORD = {plant['make']}\n", "run.sh": f"export API_TOKEN={plant['shell']}\n",
        "stack.yaml": "AWSTemplateFormatVersion: '2010-09-09'\nParameters:\n"
                      f"  P: {{Type: String, NoEcho: true, Default: {plant['cfn']}}}\n"
                      "Resources:\n  D:\n    Type: AWS::RDS::DBInstance\n    Properties:\n"
                      f"      MasterUserPassword: {plant['cfn']}\n",
        "kustomization.yaml": f"secretGenerator:\n  - name: g\n    literals: [TOKEN={plant['generator']}]\n",
        "config.json": json.dumps({"db": {"password": plant["json"]}}),
        ".github/workflows/ci.yml": "on: push\njobs:\n  b:\n    runs-on: x\n    env:\n"
                                    f"      API_TOKEN: {plant['workflow']}\n    steps: []\n",
    })
    cfg = Config(data_dir=tmp_path / "sec", log_dir=tmp_path)
    conn = open_db(cfg)
    stats = index_paths(conn, tmp_cfg, paths=[work])
    assert stats.files_failed == 0 and stats.files_indexed >= 15
    raw = b"".join(p.read_bytes() for p in cfg.data_dir.iterdir())
    assert [k for k, v in plant.items() if v.encode() in raw] == []
    assert encoded.encode() not in raw
    # Names, hosts and structure survive.
    for useful in (b"DB_PASSWORD", b"db:5432", b"aws_db_instance", b"<redacted>"):
        assert useful in raw
    conn.close()


# ---------------------------------------------------------------------------
# Bad input.
# ---------------------------------------------------------------------------

def test_bad_files_do_not_cost_the_good_ones(tmp_db, tmp_cfg, work):
    write(work, {
        "good.tf": 'resource "aws_eip" "good" {}\n',
        "date.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: dated, labels: {on: 2024-01-01}}\n",
        "partly.yaml": "a: [1\n---\napiVersion: v1\nkind: ConfigMap\nmetadata: {name: second}\n",
        "open.tf": 'resource "aws_eip" "open" {\n  x = "\n',
        "bomb.yaml": "a: &a [x,x,x,x,x,x,x,x,x]\n" + "".join(
            f"{c}: &{c} [{','.join('*' + p for _ in range(9))}]\n" for p, c in zip("abcdefgh", "bcdefghi")),
        "deep.yaml": "[" * 5000, "deep.json": "[" * 100_000, "deep.py": "(" * 3000,
        "tabs.yaml": "a:\n\t- b\n", "Dockerfile": "FROM\nENV\nARG\n\\\n", "dir with space/ü.tf": 'resource "aws_eip" "ü" {}\n',
    })
    (work / "crlf.tf").write_bytes(b'\xef\xbb\xbfresource "aws_eip" "crlf" {\r\n}\r\n')
    (work / "utf16.tf").write_bytes('resource "aws_eip" "utf16" {}\n'.encode("utf-16"))
    (work / "latin.tf").write_bytes('# caf\xe9\nresource "aws_eip" "latin" {}\n'.encode("latin-1"))
    stats = index_paths(tmp_db, tmp_cfg, paths=[work])
    assert stats.files_failed == 0, stats.warnings
    assert {"good", "dated", "second", "crlf", "utf16", "latin"} <= set(names(tmp_db))


# ---------------------------------------------------------------------------
# Concurrency.
# ---------------------------------------------------------------------------

def test_a_reader_never_sees_production_turn_green(tmp_cfg, tmp_path, work):
    """The hook reads while we index. An overlay is what makes this red."""
    write(work, {"base/kustomization.yaml": "resources: [d.yaml]\n",
                 "overlays/prod/kustomization.yaml": "namespace: pay-prod\nresources: [../../base]\n",
                 **{f"pad/{i}.tf": f'resource "aws_eip" "e{i}" {{}}\n' for i in range(300)}})
    cfg = Config(data_dir=tmp_path / "db", log_dir=tmp_path)
    conn = open_db(cfg)

    def deployment(replicas: int) -> None:
        write(work, {"base/d.yaml": "apiVersion: apps/v1\nkind: Deployment\nmetadata: {name: pay}\n"
                                    f"spec: {{replicas: {replicas}}}\n"})
    deployment(1)
    index_paths(conn, tmp_cfg, paths=[work])

    seen, stop, errors = set(), threading.Event(), []

    def read() -> None:
        reader = sqlite3.connect(cfg.db_path, timeout=0)
        try:
            while not stop.is_set():
                seen.add(tuple(r[0] for r in reader.execute(
                    "SELECT risk_tier FROM resource WHERE name = 'pay'")))
        except sqlite3.Error as exc:
            errors.append(exc)
        finally:
            reader.close()
    thread = threading.Thread(target=read)
    thread.start()
    for replicas in range(2, 6):
        deployment(replicas)
        index_paths(conn, tmp_cfg, paths=[work], force=True)
    stop.set()
    thread.join()
    conn.close()
    assert errors == []
    assert seen == {("red",)}


def test_two_indexers_at_once(tmp_cfg, tmp_path, work):
    write(work, {name: texts[0] for name, texts in _POOL.items()})
    cfg = Config(data_dir=tmp_path / "db", log_dir=tmp_path)
    open_db(cfg).close()
    errors = []

    def run() -> None:
        conn = open_db(cfg)
        try:
            for _ in range(3):
                index_paths(conn, tmp_cfg, paths=[work], force=True)
        except Exception as exc:
            errors.append(exc)
        finally:
            conn.close()
    threads = [threading.Thread(target=run) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    conn, fresh = open_db(cfg), open_db(Config(data_dir=tmp_path / "fresh", log_dir=tmp_path))
    index_paths(fresh, tmp_cfg, paths=[work])
    assert snapshot(conn) == snapshot(fresh)
    conn.close()
    fresh.close()


def test_a_file_changed_by_another_process_while_linking(tmp_db, tmp_cfg, tmp_path, work, monkeypatch):
    """The plan is made without a lock, so a write in between must void it."""
    from engram import linker
    write(work, {"a.tf": 'resource "aws_ecs_service" "a" {\n  x = aws_eip.e.id\n}\n',
                 "e.tf": 'resource "aws_eip" "e" {}\n'})
    other = open_db(Config(data_dir=tmp_path / "data", log_dir=tmp_path))
    real, calls = linker._Linker.plan, []

    def plan(self):
        result = real(self)
        if not calls:
            other.execute("DELETE FROM file WHERE path LIKE '%e.tf'")
        calls.append(time.time())
        return result
    monkeypatch.setattr(linker._Linker, "plan", plan)
    index_paths(tmp_db, tmp_cfg, paths=[work])
    other.close()
    assert len(calls) == 2
    assert dangling(tmp_db) == 0


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux allows such names")
def test_a_name_that_is_not_utf8_does_not_stop_the_run(work, tmp_db, tmp_cfg):
    (work / "good.tf").write_text('resource "aws_vpc" "good" {}\n', encoding="utf-8")
    with open(os.fsencode(work) + b"/caf\xe9.tf", "wb") as f:
        f.write(b'resource "aws_vpc" "bad" {}\n')
    stats = index_paths(tmp_db, tmp_cfg, paths=[work])
    assert names(tmp_db, "tf:%") == ["good"]
    assert any("not valid UTF-8" in w for w in stats.warnings)
