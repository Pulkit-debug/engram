"""Edges and environments that no single file can state on its own."""

import json
from textwrap import dedent

import pytest

from engram.crawler import index_paths


@pytest.fixture
def index(tmp_db, tmp_cfg, tmp_path):
    """Write files, index them, and answer questions about the graph."""
    return Repo(tmp_db, tmp_cfg, tmp_path / "work")


class Repo:
    def __init__(self, conn, cfg, root):
        self.conn, self.cfg, self.root = conn, cfg, root

    def __call__(self, files: dict[str, str], *roots: str):
        for name, text in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(dedent(text))
        self.stats = index_paths(self.conn, self.cfg,
                                 paths=[self.root / r for r in roots] or [self.root])
        assert self.stats.files_failed == 0, self.stats.warnings
        return self

    def edges(self, rel: str = "DEPENDS_ON") -> set[tuple[str, str]]:
        """(source, target) as 'kind name', for edges between resources."""
        return {(f"{r[0]} {r[1]}", f"{r[2]} {r[3]}") for r in self.conn.execute(
            "SELECT s.kind, s.name, d.kind, d.name FROM edge e JOIN resource s ON s.uid = e.src_id "
            "JOIN resource d ON d.uid = e.dst_id WHERE e.rel_type = ?", (rel,))}

    def edge_files(self, rel: str = "DEPENDS_ON") -> set[tuple[str, str]]:
        """The same edges as (source file, target file), relative to the root."""
        return {(self._rel(r[0]), self._rel(r[1])) for r in self.conn.execute(
            "SELECT s.file_path, d.file_path FROM edge e JOIN resource s ON s.uid = e.src_id "
            "JOIN resource d ON d.uid = e.dst_id WHERE e.rel_type = ?", (rel,))}

    def env(self, name: str, kind: str = "%") -> str:
        rows = {r[0] for r in self.conn.execute(
            "SELECT environment FROM resource WHERE name = ? AND kind LIKE ?", (name, kind))}
        assert len(rows) == 1, (name, rows)
        return rows.pop()

    def one(self, name: str, kind: str = "%") -> dict:
        rows = self.conn.execute(
            "SELECT * FROM resource WHERE name = ? AND kind LIKE ?", (name, kind)).fetchall()
        assert len(rows) == 1, (name, len(rows))
        return {**rows[0], "properties": json.loads(rows[0]["properties"])}

    def _rel(self, path: str) -> str:
        return path.removeprefix(str(self.root.resolve())).strip("/\\").replace("\\", "/")


# ---------------------------------------------------------------------------
# Terraform.
# ---------------------------------------------------------------------------

def test_terraform_reference_into_a_neighbouring_file(index):
    repo = index({
        "infra/rds.tf": 'resource "aws_db_instance" "main" {\n  identifier = "payments"\n}\n',
        "infra/main.tf": '''
            resource "aws_ecs_service" "api" {
              environment = { DB = aws_db_instance.main.endpoint }
              depends_on  = [aws_lb.front]
            }
            resource "aws_lb" "front" {}
        ''',
        # Same address, other module: not what api refers to.
        "other/rds.tf": 'resource "aws_db_instance" "main" {}\n',
    })
    assert repo.edge_files() == {("infra/main.tf", "infra/rds.tf"), ("infra/main.tf", "infra/main.tf")}
    assert ("tf:aws_ecs_service api", "tf:aws_db_instance main") in repo.edges()


def test_terraform_reference_through_locals_in_another_file(index):
    repo = index({
        "locals.tf": '''
            locals {
              db_host = local.db.host
              db      = { host = aws_db_instance.main.address }
            }
        ''',
        "rds.tf": 'resource "aws_db_instance" "main" {}\n',
        "app.tf": 'resource "aws_lambda_function" "f" {\n  environment { variables = { H = local.db_host } }\n}\n',
    })
    assert repo.edges() == {("tf:aws_lambda_function f", "tf:aws_db_instance main")}


def test_terraform_module_uses_what_its_source_declares(index):
    repo = index({
        "live/main.tf": 'module "db" {\n  source = "../modules/rds"\n  env = "prod"\n}\n'
                        'resource "aws_ecs_service" "api" {\n  x = module.db.endpoint\n}\n',
        "modules/rds/main.tf": 'resource "aws_db_instance" "this" {}\n',
    })
    assert ("tf:module db", "tf:aws_db_instance this") in repo.edges("USES")
    assert ("tf:aws_ecs_service api", "tf:module db") in repo.edges()


def test_terragrunt_dependency_between_units(index):
    repo = index({
        "live/prod/db/terragrunt.hcl": 'terraform {\n  source = "../../../modules/rds"\n}\n',
        "live/prod/app/terragrunt.hcl": 'dependency "db" {\n  config_path = "../db"\n}\n',
        "modules/rds/main.tf": 'resource "aws_db_instance" "this" {}\n',
    })
    assert ("live/prod/app/terragrunt.hcl", "live/prod/db/terragrunt.hcl") in repo.edge_files()
    # Shared code runs in production because a production unit uses it.
    assert repo.env("this") == "production"


def test_cloud_name_resolves_variables_of_the_same_module(index):
    repo = index({
        "m/variables.tf": 'variable "env" {\n  default = "prod"\n}\nvariable "team" {}\n',
        "m/locals.tf": 'locals {\n  prefix = "payments-${var.env}"\n}\n',
        "m/main.tf": '''
            resource "aws_db_instance" "a" { identifier = "${local.prefix}-db" }
            resource "aws_s3_bucket" "b" { bucket = "${var.team}-logs" }
            resource "aws_instance" "c" { tags = { Name = "bastion" } }
            resource "aws_eip" "d" {}
        ''',
        "n/variables.tf": 'variable "env" {\n  default = "dev"\n}\n',
    })
    assert repo.one("a")["properties"]["cloud_name"] == "payments-prod-db"
    assert repo.one("b")["properties"]["cloud_name"] == "${var.team}-logs"
    assert repo.one("c")["properties"]["cloud_name"] == "bastion"
    assert "cloud_name" not in repo.one("d")["properties"]


def test_cloud_name_stays_open_when_tfvars_disagree(index):
    repo = index({
        "variables.tf": 'variable "env" {}\n',
        "main.tf": 'resource "aws_db_instance" "a" {\n  identifier = "pay-${var.env}"\n}\n',
        "envs/prod.tfvars": 'env = "prod"\n',
        "envs/dev.tfvars": 'env = "dev"\n',
    })
    assert repo.one("a")["properties"]["cloud_name"] == "pay-${var.env}"
    # It may be applied with prod.tfvars, and that is the reading that matters.
    assert repo.env("a") == "production"


# ---------------------------------------------------------------------------
# Kubernetes.
# ---------------------------------------------------------------------------

WORKLOAD = """
    apiVersion: apps/v1
    kind: Deployment
    metadata: {name: payments, namespace: shop}
    spec:
      template:
        metadata: {labels: {app: payments, tier: web}}
        spec:
          serviceAccountName: payments-sa
          initContainers:
            - name: migrate
              image: registry.local:5000/team/migrate:1.2
              envFrom: [{secretRef: {name: migrate-secret}}]
          containers:
            - name: app
              image: ghcr.io/acme/payments@sha256:0123
              envFrom: [{configMapRef: {name: payments-config}}]
              env:
                - name: DB_PASSWORD
                  valueFrom: {secretKeyRef: {name: db-secret, key: password}}
                - {name: LEDGER_URL, value: "http://ledger.shop.svc.cluster.local:8080/v1"}
          volumes:
            - {name: data, persistentVolumeClaim: {claimName: payments-data}}
            - name: all
              projected: {sources: [{configMap: {name: projected-config}}]}
          imagePullSecrets: [{name: registry-creds}]
"""


def manifest(kind: str, name: str, namespace: str = "shop", body: str = "", api: str = "v1") -> str:
    ns = f"\n  namespace: {namespace}" if namespace else ""
    return f"apiVersion: {api}\nkind: {kind}\nmetadata:\n  name: {name}{ns}\n{body}"


def test_workload_depends_on_everything_its_pod_mounts_or_reads(index):
    names = {"ConfigMap": ["payments-config", "projected-config", "unrelated"],
             "Secret": ["db-secret", "migrate-secret", "registry-creds"],
             "PersistentVolumeClaim": ["payments-data"], "ServiceAccount": ["payments-sa"],
             "Service": ["ledger"]}
    files = {f"k8s/{kind}.yaml": "\n---\n".join(manifest(kind, n) for n in found)
             for kind, found in names.items()}
    repo = index({**files, "k8s/deploy.yaml": WORKLOAD})
    wanted = {("k8s:Deployment payments", f"k8s:{kind} {n}")
              for kind, found in names.items() for n in found if n != "unrelated"}
    assert repo.edges() == wanted


def test_service_ingress_hpa_and_pdb_follow_the_workload(index):
    repo = index({
        "deploy.yaml": WORKLOAD,
        "svc.yaml": manifest("Service", "payments", body="spec: {selector: {app: payments}}\n"),
        "ingress.yaml": manifest("Ingress", "web", api="networking.k8s.io/v1", body=(
            "spec: {rules: [{http: {paths: [{backend: {service: {name: payments}}}]}}]}\n")),
        "hpa.yaml": manifest("HorizontalPodAutoscaler", "hpa", api="autoscaling/v2", body=(
            "spec: {scaleTargetRef: {kind: Deployment, name: payments}}\n")),
        "pdb.yaml": manifest("PodDisruptionBudget", "pdb", api="policy/v1", body=(
            "spec: {selector: {matchLabels: {app: payments}}}\n")),
        # Selects a label the pod does not have.
        "other.yaml": manifest("Service", "other", body="spec: {selector: {app: payments, tier: db}}\n"),
    })
    assert repo.edges() == {
        ("k8s:Service payments", "k8s:Deployment payments"),
        ("k8s:Ingress web", "k8s:Service payments"),
        ("k8s:HorizontalPodAutoscaler hpa", "k8s:Deployment payments"),
        ("k8s:PodDisruptionBudget pdb", "k8s:Deployment payments"),
    }


def test_a_name_only_matches_in_its_own_namespace(index):
    repo = index({
        "a/deploy.yaml": WORKLOAD,
        "a/config.yaml": manifest("ConfigMap", "payments-config", "billing"),
        "b/config.yaml": manifest("ConfigMap", "payments-config", "shop"),
    })
    assert repo.edge_files() == {("a/deploy.yaml", "b/config.yaml")}


def test_a_name_never_matches_across_repositories(index):
    files = {"one/.git/HEAD": "", "one/deploy.yaml": WORKLOAD, "two/.git/HEAD": "",
             "two/config.yaml": manifest("ConfigMap", "payments-config")}
    assert index(files).edges() == set()


def test_overlay_gives_namespace_and_environment_to_its_base(index):
    repo = index({
        "base/kustomization.yaml": "resources: [deploy.yaml, config.yaml]\n",
        "base/deploy.yaml": WORKLOAD.replace(", namespace: shop", ""),
        "base/config.yaml": manifest("ConfigMap", "payments-config", ""),
        "overlays/prod/kustomization.yaml": "namespace: payments-prod\nresources: [../../base]\n",
        "overlays/prod/db-secret.yaml": manifest("Secret", "db-secret", "payments-prod"),
    })
    deploy = repo.one("payments")
    assert (deploy["namespace"], deploy["environment"], deploy["risk_tier"]) == (
        "payments-prod", "production", "red")
    assert ("k8s:Deployment payments", "k8s:Secret db-secret") in repo.edges()


def test_base_with_several_overlays_keeps_its_namespace_but_takes_the_worst_tier(index):
    repo = index({
        "base/kustomization.yaml": "resources: [deploy.yaml]\n",
        "base/deploy.yaml": WORKLOAD.replace(", namespace: shop", ""),
        "overlays/dev/kustomization.yaml": "namespace: pay-dev\nresources: [../../base]\n",
        "overlays/prod/kustomization.yaml": "namespace: pay-prod\nresources: [../../base]\n",
    })
    deploy = repo.one("payments")
    assert deploy["namespace"] == ""
    assert deploy["properties"]["namespaces"] == ["pay-dev", "pay-prod"]
    assert deploy["risk_tier"] == "red"


def test_kustomize_cycle_terminates(index):
    index({"a/kustomization.yaml": "resources: [../b]\n", "b/kustomization.yaml": "resources: [../a]\n"})


def test_custom_resource_depends_on_its_definition(index):
    repo = index({
        "crd.yaml": manifest("CustomResourceDefinition", "queues.acme.io", "",
                             "spec: {group: acme.io, names: {kind: Queue}}\n", "apiextensions.k8s.io/v1"),
        "queue.yaml": manifest("Queue", "orders", api="acme.io/v1"),
    })
    assert repo.edges() == {("k8s:Queue orders", "k8s:CustomResourceDefinition queues.acme.io")}


# ---------------------------------------------------------------------------
# Compose, Helm, scripts.
# ---------------------------------------------------------------------------

def test_compose_override_file_reaches_the_main_file(index):
    repo = index({
        "docker-compose.yml": "services: {db: {image: postgres}}\n",
        "docker-compose.override.yml": "services: {api: {image: x, depends_on: [db]}}\n",
        "elsewhere/docker-compose.yml": "services: {db: {image: mysql}}\n",
    })
    assert repo.edge_files() == {("docker-compose.override.yml", "docker-compose.yml")}


def test_compose_service_depends_on_build_env_file_and_extended_service(index):
    repo = index({
        "compose.yaml": """
            services:
              api:
                build: {context: ./api, dockerfile: Dockerfile.prod}
                env_file: [./config/api.env]
                extends: {file: common/base.yaml, service: base}
        """,
        "common/base.yaml": "x: 1\n",
        "common/compose.yaml": "services: {base: {image: x}}\n",
        "api/Dockerfile.prod": "FROM python:3.12\n",
        "config/api.env": "A=1\n",
    })
    assert repo.edges() == {("compose:service api", "docker:image api"),
                            ("compose:service api", "env:file api.env")}


def test_helm_templates_resolve_inside_their_chart(index):
    chart = {
        "Chart.yaml": "name: pay\nversion: 1.0.0\n",
        "values.yaml": "nameOverride: ''\n",
        "templates/_helpers.tpl": '{{- define "pay.fullname" -}}{{ .Release.Name }}-api{{- end }}',
        "templates/deploy.yaml": """
            apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: {{ include "pay.fullname" . }}
            spec:
              template:
                metadata: {labels: {app: {{ .Chart.Name }}}}
                spec:
                  containers:
                    - envFrom: [{configMapRef: {name: {{ include "pay.fullname" . }}}}]
        """,
        "templates/config.yaml": 'apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: {{ include "pay.fullname" . }}\n',
    }
    repo = index({**{f"one/{k}": v for k, v in chart.items()},
                  **{f"two/{k}": v for k, v in chart.items()},
                  "one/values-prod.yaml": "replicas: 9\n"})
    assert repo.edge_files() == {("one/templates/deploy.yaml", "one/templates/config.yaml"),
                                 ("two/templates/deploy.yaml", "two/templates/config.yaml")}
    tiers = dict(repo.conn.execute(
        "SELECT replace(file_path, '\\', '/') LIKE '%/one/%', risk_tier FROM resource WHERE kind = 'k8s:Deployment'").fetchall())
    assert tiers == {1: "red", 0: "green"}      # only one of them has production values


def test_umbrella_chart_depends_on_the_local_chart(index):
    repo = index({
        "umbrella/Chart.yaml": "name: umbrella\nversion: 1.0.0\ndependencies:\n"
                               "  - {name: api, version: 1.x, repository: 'file://../api'}\n"
                               "  - {name: redis, version: 17.x, repository: 'https://charts.example.com'}\n",
        "api/Chart.yaml": "name: api\nversion: 1.0.0\n",
    })
    assert repo.edges() == {("helm:chart umbrella", "helm:chart api")}
    assert repo.conn.execute("SELECT dst_id FROM edge WHERE dst_kind = 'technology'").fetchall()[0][0] == "redis"
    assert repo.conn.execute("SELECT 1 FROM technology WHERE name = 'redis'").fetchone()


def test_deployment_and_service_of_one_name_stay_apart(index):
    """An image belongs to the Deployment, not to the Service declared after it."""
    repo = index({"all.yaml": WORKLOAD + "\n---\n" + manifest(
        "Service", "payments", body="spec: {selector: {app: payments}}\n")})
    sources = {r[0] for r in repo.conn.execute(
        "SELECT r.kind FROM edge e JOIN resource r ON r.uid = e.src_id WHERE e.dst_kind = 'technology'")}
    assert sources == {"k8s:Deployment"}


# ---------------------------------------------------------------------------
# Environment variables.
# ---------------------------------------------------------------------------

def uses_env(repo) -> set[tuple[str, str]]:
    return {(repo._rel(r[0]), repo._rel(r[1])) for r in repo.conn.execute(
        "SELECT e.src_id, n.file_path FROM edge e JOIN entity n ON n.uid = e.dst_id "
        "WHERE e.rel_type = 'USES_ENV' AND e.src_kind = 'file'")}


def test_env_reference_prefers_its_own_repository(index):
    repo = index({
        "a/.git/HEAD": "", "a/app.py": "import os\nos.getenv('LEDGER_TOKEN_TTL')\n",
        "a/.env": "LEDGER_TOKEN_TTL=5\n",
        "b/.git/HEAD": "", "b/.env": "LEDGER_TOKEN_TTL=6\n",
        "c/.git/HEAD": "", "c/app.py": "import os\nos.environ['LEDGER_TOKEN_TTL']\n",
    })
    # c defines it nowhere, so both definitions are candidates.
    assert uses_env(repo) == {("a/app.py", "a/.env"), ("c/app.py", "a/.env"), ("c/app.py", "b/.env")}


def test_generic_env_name_links_only_upwards(index):
    repo = index({
        "web/src/app.js": "app.listen(process.env.PORT)\n", "web/.env": "PORT=1\n",
        "mail/.env": "PORT=2\n", "mail/app.py": "import os\nos.environ['PORT']\n",
    })
    assert uses_env(repo) == {("web/src/app.js", "web/.env"), ("mail/app.py", "mail/.env")}


# ---------------------------------------------------------------------------
# Which signal decides the environment.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path, body, expected", [
    ("envs/dev/main.tf", 'resource "aws_db_instance" "x" { identifier = "payments-prod" }', "production"),
    ("envs/prod/main.tf", 'resource "aws_db_instance" "x" { tags = { Environment = "staging" } }', "staging"),
    ("envs/prod/main.tf", 'resource "aws_db_instance" "x" { tags = { tier = "backend" } }', "production"),
    ("envs/prod/main.tf", 'resource "aws_db_instance" "x" { identifier = "load-test" }', "production"),
    ("envs/prod/main.tf", 'resource "aws_db_instance" "x" {}', "production"),
    ("app/main.tf", 'resource "aws_db_instance" "x" {}', ""),
])
def test_the_resource_outranks_its_directory(index, path, body, expected):
    assert index({path: body + "\n"}).env("x") == expected


def test_environment_from_auto_tfvars_and_locals_of_the_module(index):
    repo = index({
        "a/main.tf": 'resource "aws_eip" "a" {}\n', "a/terraform.tfvars": 'environment = "production"\n',
        "b/main.tf": 'resource "aws_eip" "b" {}\n', "b/locals.tf": 'locals {\n  env = "staging"\n}\n',
        "c/main.tf": 'resource "aws_eip" "c" {\n  tags = { env = var.env }\n}\n',
        "c/prod.auto.tfvars": 'env = "prod"\n', "c/variables.tf": 'variable "env" {\n  default = "dev"\n}\n',
    })
    assert [repo.env(n) for n in "abc"] == ["production", "staging", "production"]


@pytest.mark.parametrize("checkout, root, expected", [
    ("dev/infra", "dev/infra", ""),             # a checkout below ~/dev
    ("dev/infra", "dev", ""),                   # and ~/dev itself as the root
    ("live/infra/prod", "live/infra/prod", "production"),
])
def test_directories_around_the_checkout_do_not_count(index, checkout, root, expected):
    repo = index({f"{checkout}/main.tf": 'resource "aws_eip" "x" {}\n',
                  f"{checkout}/.git/HEAD": ""}, root)
    assert repo.env("x") == expected
