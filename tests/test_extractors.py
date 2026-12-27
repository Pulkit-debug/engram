"""Targeted extractor tests — each pins one contract."""

from pathlib import Path

import pytest

from engram.extractors.base import get_extractor
from engram.extractors.compose_ext import DockerComposeExtractor
from engram.extractors.devops_ext import (
    EnvFileExtractor, JenkinsfileExtractor, MakefileExtractor, ShellExtractor,
)
from engram.extractors.dockerfile import DockerfileExtractor
from engram.extractors.helm_ext import HelmChartExtractor
from engram.extractors.python_ext import PythonExtractor
from engram.extractors.terraform_ext import TerraformExtractor
from engram.extractors.yaml_ext import YAMLExtractor


def test_dockerfile_extracts_env_port_and_image():
    content = (
        "FROM python:3.12-slim\n"
        "ENV DATABASE_URL=postgres://x\n"
        "ENV STRIPE_KEY=\n"
        "EXPOSE 8080\n"
        "CMD [\"python\", \"app.py\"]\n"
    )
    res = DockerfileExtractor().extract(Path("services/foo/Dockerfile"), content)
    assert any(e.entity_type == "env_var" and e.name == "DATABASE_URL" for e in res.entities)
    assert any(e.entity_type == "port" and e.name == "8080" for e in res.entities)
    assert any(r.kind == "docker:image" for r in res.resources)
    assert "docker" in res.technologies


def test_terraform_extracts_resources_and_depends_on():
    content = (
        'provider "aws" {}\n'
        'resource "aws_db_instance" "prod_db" {\n'
        '  identifier = "prod-db"\n'
        '  engine     = "postgres"\n'
        '  tags = { Environment = "production" }\n'
        '}\n'
        'resource "aws_ecs_service" "api" {\n'
        '  name       = "api"\n'
        '  depends_on = [aws_db_instance.prod_db]\n'
        '}\n'
    )
    res = TerraformExtractor().extract(Path("infra/prod/main.tf"), content)
    names = {r.name for r in res.resources}
    assert {"prod_db", "api"} <= names
    by_name = {r.name: r for r in res.resources}
    assert by_name["prod_db"].environment == "production"
    # `api` should DEPENDS_ON `prod_db` (explicit edge).
    assert any(
        e.rel_type == "DEPENDS_ON" and e.source_name == "api" and e.target_name == "prod_db"
        for e in res.edges
    )


def test_yaml_k8s_extracts_deployment_with_env_marker():
    content = (
        "apiVersion: apps/v1\n"
        "kind: Deployment\n"
        "metadata:\n"
        "  name: payments\n"
        "  namespace: prod\n"
        "  labels:\n"
        "    environment: production\n"
        "spec:\n"
        "  template:\n"
        "    spec:\n"
        "      containers:\n"
        "      - name: app\n"
        "        image: payments:1.0\n"
        "        env:\n"
        "        - name: DATABASE_URL\n"
        "          value: x\n"
    )
    res = YAMLExtractor().extract(Path("k8s/payments.yaml"), content)
    assert any(r.kind == "k8s:Deployment" and r.name == "payments" for r in res.resources)
    assert any(r.environment == "production" for r in res.resources)
    assert any(e.name == "DATABASE_URL" for e in res.entities)


def test_compose_extracts_services_and_depends_on():
    content = (
        "services:\n"
        "  web:\n"
        "    image: nginx:1.25\n"
        "    depends_on: [db]\n"
        "    environment:\n"
        "      DATABASE_URL: x\n"
        "  db:\n"
        "    image: postgres:15\n"
    )
    res = DockerComposeExtractor().extract(Path("compose.yml"), content)
    kinds = {r.name for r in res.resources}
    assert {"web", "db"} <= kinds
    assert any(e.rel_type == "DEPENDS_ON" and e.source_name == "web" and e.target_name == "db"
               for e in res.edges)


def test_helm_chart_extracts_metadata_and_deps():
    content = (
        "apiVersion: v2\n"
        "name: payments-chart\n"
        "version: 1.0.0\n"
        "appVersion: 1.2.3\n"
        "type: application\n"
        "dependencies:\n"
        "  - name: postgresql\n"
        "    version: 12.0.0\n"
        "    repository: https://charts.bitnami.com/bitnami\n"
    )
    res = HelmChartExtractor().extract(Path("chart/Chart.yaml"), content)
    assert any(r.kind == "helm:chart" for r in res.resources)
    assert any(
        e.target_name == "postgresql" and e.rel_type == "DEPENDS_ON" for e in res.edges
    )


def test_jenkinsfile_extracts_stages_and_envs():
    content = (
        "pipeline {\n"
        "  agent { docker { image 'python:3.12-slim' } }\n"
        "  environment { DATABASE_URL = 'postgres://x' }\n"
        "  stages {\n"
        "    stage('Build') { steps { sh 'echo' } }\n"
        "    stage('Deploy') { steps { sh 'kubectl apply' } }\n"
        "  }\n"
        "}\n"
    )
    res = JenkinsfileExtractor().extract(Path("Jenkinsfile"), content)
    stage_names = {r.name for r in res.resources if r.kind == "jenkins:stage"}
    assert stage_names == {"Build", "Deploy"}
    assert any(e.name == "DATABASE_URL" and e.entity_type == "env_var" for e in res.entities)


def test_makefile_extracts_targets():
    content = (
        "TARGET=foo\n"
        "all: build test\n"
        "build:\n"
        "\tgcc -o foo foo.c\n"
        "test:\n"
        "\t./foo --self-test\n"
    )
    res = MakefileExtractor().extract(Path("Makefile"), content)
    targets = {r.name for r in res.resources if r.kind == "make:target"}
    assert {"all", "build", "test"} <= targets


def test_shell_extracts_exports_and_refs():
    content = (
        "#!/bin/bash\n"
        "export DATABASE_URL=postgres://x\n"
        "echo $STRIPE_KEY\n"
        "source ./common.sh\n"
    )
    res = ShellExtractor().extract(Path("deploy.sh"), content)
    assert any(e.name == "DATABASE_URL" and e.entity_type == "env_var" for e in res.entities)
    assert any(e.name == "STRIPE_KEY" and e.entity_type == "env_ref" for e in res.entities)
    assert any(e.rel_type == "SOURCES" and e.target_name == "./common.sh" for e in res.edges)


def test_env_file_extracts_pairs():
    content = "FOO=bar\n# comment\nBAZ=\"quoted value\"\nLOG_LEVEL=INFO\n"
    res = EnvFileExtractor().extract(Path(".env"), content)
    by_name = {e.name: e for e in res.entities if e.entity_type == "env_var"}
    assert by_name["FOO"].value == "bar"
    assert by_name["BAZ"].value == "quoted value"
    assert "LOG_LEVEL" in by_name


def test_python_extracts_env_refs_and_imports():
    content = (
        "import os\n"
        "from typing import Any\n"
        "def fn():\n"
        "    return os.environ['DATABASE_URL']\n"
        "class X:\n    pass\n"
    )
    res = PythonExtractor().extract(Path("svc.py"), content)
    assert any(e.entity_type == "env_ref" and e.name == "DATABASE_URL" for e in res.entities)
    assert any(e.entity_type == "function" and e.name == "fn" for e in res.entities)
    assert any(e.entity_type == "class" and e.name == "X" for e in res.entities)


# ---------------------------------------------------------------------------
# Realistic files, one per format.
# ---------------------------------------------------------------------------

def run(name: str, text: str):
    from textwrap import dedent
    path = Path("/x/svc") / name
    return get_extractor(path).extract(path, dedent(text))


def names(result, kind: str = "") -> list[str]:
    return [r.name for r in result.resources if r.kind.startswith(kind)]


def entities(result, entity_type: str) -> dict[str, str]:
    return {e.name: e.value for e in result.entities if e.entity_type == entity_type}


def targets(result, rel: str = "DEPENDS_ON") -> set[str]:
    return {f"{e.target_type} {e.target_name}".strip() for e in result.edges if e.rel_type == rel}


def test_terraform_hard_syntax():
    r = run("main.tf", '''
        /* resource "aws_x" "dead" { } */
        resource "aws_iam_policy" "p" {
          policy = jsonencode({ S = [{ R = "${aws_s3_bucket.b.arn}/*" }] })  # } {
          description = <<-EOT
            resource "aws_fake" "no" {
            it's "quoted ${aws_kms_key.k.arn}
          EOT
        }
        resource "aws_s3_bucket" "b" { bucket = "acme" }
        resource "aws_instance" "my-web" {
          for_each = toset(data.aws_subnets.s.ids)
          dynamic "ebs" {
            for_each = var.disks
            content { key = aws_kms_key.k[0].arn }
          }
          user_data = templatefile("${path.module}/x.sh", { q = module.q["a"].url })
          tags      = merge(local.tags, { Name = "web", Env = "prod" })
        }
        data "aws_subnets" "s" {}
        module "q" {
          source = "terraform-aws-modules/sqs/aws"
        }
        resource "aws_eip" "after" {}
    ''')
    assert names(r) == ["p", "b", "my-web", "s", "q", "after"]
    assert {(e.source_name, e.target_name) for e in r.edges if e.rel_type == "DEPENDS_ON"} == {
        ("p", "b"), ("p", "k"), ("my-web", "s"), ("my-web", "k"), ("my-web", "q")}
    assert next(x for x in r.resources if x.name == "my-web").environment == "production"


def test_dockerfile_stages_flags_and_heredocs():
    r = run("Dockerfile", r'''
        ARG PY=3.12
        FROM --platform=$BUILDPLATFORM python:${PY}-slim AS build
        RUN pip install \
            # a comment in between
            foo
        FROM build AS test
        FROM localhost:5000/acme/base:1 AS final
        COPY --from=build /a /b
        COPY --from=nginx:1.25 /etc/nginx /x
        COPY <<EOF /etc/app.conf
        FROM evil:1
        ENV BAD=1
        EOF
        ENV A=1 B="two words"
        ENV LEGACY some value
        EXPOSE 80/tcp 443 $PORT
        RUN echo $HOME ${DATABASE_URL:-x} $A
    ''')
    props = r.resources[0].properties
    assert props["base_images"] == ["python:3.12-slim", "localhost:5000/acme/base:1", "nginx:1.25"]
    assert props["final_base"] == "localhost:5000/acme/base:1"
    assert {e.target_name for e in r.edges} == {"python", "base", "nginx"}
    assert entities(r, "env_var") == {"A": "1", "B": "two words", "LEGACY": "some value"}
    assert set(entities(r, "env_ref")) == {"DATABASE_URL", "PORT"}
    assert set(entities(r, "port")) == {"80", "443"}


def test_compose_long_forms():
    r = run("compose.yaml", '''
        x-common: &c {restart: always, environment: {A: 1, DEBUG: yes}}
        services:
          web:
            <<: *c
            image: ${REG:-ghcr.io}/acme/web:${TAG:-latest}
            ports: ["127.0.0.1:8080:80/tcp", {target: 443, published: 8443}]
            depends_on: {db: {condition: service_healthy}}
            volumes: ["data:/var/lib", "./src:/src:ro", {type: volume, source: logs, target: /l}]
            env_file: [{path: ./a.env, required: false}, b.env]
            deploy: {labels: {environment: production}}
          db: {image: "postgres:15", environment: ["REPLICA_HOST=cache", "TOKEN", "MODE=cache"]}
          cache: {build: ., network_mode: "service:db"}
        volumes: {data: , logs: {external: true, name: prod-logs}}
    ''')
    assert names(r, "compose:service") == ["web", "db", "cache"]
    assert r.resources[0].environment == "production"
    assert {(e.source_name, e.target_name) for e in r.edges if e.rel_type in ("DEPENDS_ON", "MOUNTS")} == {
        ("web", "db"), ("web", "data"), ("web", "logs"), ("web", "./a.env"), ("web", "b.env"),
        ("db", "cache"), ("cache", "db"), ("cache", "./Dockerfile")}
    assert entities(r, "env_var") == {"A": "1", "DEBUG": "yes", "REPLICA_HOST": "cache", "MODE": "cache"}
    assert set(entities(r, "env_ref")) == {"TOKEN", "REG", "TAG"}
    assert set(entities(r, "port")) == {"80", "443"}


def test_kubernetes_less_common_kinds():
    r = run("all.yaml", '''
        apiVersion: batch/v1
        kind: CronJob
        metadata: {name: nightly}
        spec:
          schedule: "0 3 * * *"
          jobTemplate: {spec: {template: {spec: {
            containers: [{image: "acme/report:v1", envFrom: [{secretRef: {name: rep}}]}],
            volumes: [{csi: {driver: x, volumeAttributes: {secretProviderClass: spc}}}]}}}}
        ---
        apiVersion: apps/v1
        kind: StatefulSet
        metadata: {name: pg}
        spec: {serviceName: pg-headless, volumeClaimTemplates: [{metadata: {name: data}, spec: {storageClassName: gp3}}]}
        ---
        apiVersion: v1
        kind: List
        items:
          - {apiVersion: v1, kind: ServiceAccount, metadata: {name: sa}}
          - {apiVersion: rbac.authorization.k8s.io/v1, kind: RoleBinding, metadata: {name: rb},
             roleRef: {kind: ClusterRole, name: view}, subjects: [{kind: ServiceAccount, name: sa}]}
    ''')
    assert names(r) == ["nightly", "pg", "sa", "rb"]
    assert targets(r) == {
        "k8s:Secret rep", "k8s:SecretProviderClass spc", "k8s:Service pg-headless", "k8s:StorageClass gp3",
        "k8s:ClusterRole view", "k8s:ServiceAccount sa"}


def test_github_actions():
    r = run(".github/workflows/deploy.yml", '''
        name: Deploy
        on: {push: {branches: [main]}}
        env: {AWS_REGION: us-east-1}
        jobs:
          build:
            runs-on: ubuntu-latest
            services: {pg: {image: "postgres:15"}}
            steps: [{run: "echo ${{ secrets.NPM_TOKEN }}"}]
          prod: {needs: build, environment: {name: production}, uses: ./.github/workflows/reuse.yml}
    ''')
    assert names(r) == ["Deploy", "build", "prod"]
    assert r.resources[2].environment == "production"
    assert "gha:job build" in targets(r) and "postgres" in targets(r, "USES")
    assert entities(r, "env_var") == {"AWS_REGION": "us-east-1"} and "NPM_TOKEN" in entities(r, "env_ref")


def test_gitlab_ci_with_reference_tags():
    r = run(".gitlab-ci.yml", '''
        stages: [build, deploy]
        .base: {script: [x]}
        build: {stage: build, image: "node:20", script: [make]}
        deploy: {stage: deploy, needs: [{job: build}], environment: production, script: [!reference [.base, script]]}
    ''')
    assert names(r, "gitlab-ci:job") == ["build", "deploy"]
    assert targets(r) == {"gitlab-ci:job build"} and r.resources[2].environment == "production"


def test_jenkinsfile():
    r = run("Jenkinsfile", '''
        // agent { docker { image 'evil' } }
        pipeline {
          agent { docker { image 'maven:3.9' } }
          environment { URL = "https://x/${env.BRANCH}"  // trailing
            CREDS = credentials('aws') }
          stages { stage('Build') { steps { sh "a }" } } stage("Deploy prod") { steps { echo env.DB_HOST } } }
        }
    ''')
    assert names(r, "jenkins:stage") == ["Build", "Deploy prod"]
    assert targets(r, "USES") == {"maven"}
    assert entities(r, "env_var") == {"URL": "https://x/${env.BRANCH}", "CREDS": "credentials('aws')"}
    assert set(entities(r, "env_ref")) == {"BRANCH", "DB_HOST"}


def test_makefile_and_shell():
    r = run("Makefile", "export ENV ?= prod\nVAR := a:b\n.PHONY: all\nall build: dep\n%.o: %.c\ndeploy-prod: ; @echo\n")
    assert names(r, "make:target") == ["all", "build", "deploy-prod"]
    assert entities(r, "make_var") == {"ENV": "prod", "VAR": "a:b"}

    r = run("run.sh", '''
        source "$(dirname "$0")/lib/common.sh"
        . "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/env.sh"
        export A=1 B="two words"
        export D=${D:-x}
        E=5
        for F in 1 2; do echo $F $E ${H:?needed}; done # $COMMENT
    ''')
    assert targets(r, "SOURCES") == {"./lib/common.sh", "./env.sh"}
    assert entities(r, "env_var") == {"A": "1", "B": "two words", "D": "${D:-x}"}
    assert set(entities(r, "env_ref")) == {"D", "H"}


def test_env_file_variants():
    r = run(".env.production", '''
        # comment
        export B='q # not comment'
        C="multi
        line" # c
        D=plain # comment
        lower.case=x
        G=a=b=c
        E=
    '''.replace("        ", ""))
    assert entities(r, "env_var") == {
        "B": "q # not comment", "C": "multi\nline", "D": "plain", "lower.case": "x", "G": "a=b=c", "E": ""}


def test_python_and_js_environment_reads():
    r = run("a.py", '''
        import os
        from os import environ
        os.environ["A"]; os.getenv("B", "d"); environ.get("C"); "F" in os.environ
        os.environ["WRITTEN"] = "1"
    ''')
    assert set(entities(r, "env_ref")) == {"A", "B", "C", "F"}

    r = run("a.ts", '''
        // import dead from 'dead'
        import { a,
          b } from "multi";
        const s = "class NotAClass {"; const u = 'https://x//y';
        const { DB_URL, PORT = 3000, HOST: host, ...rest } = process.env;
        const r = require('fs'); process.env.WRITTEN = '1';
        const v = import.meta.env.VITE_API, m = import.meta.env.MODE, q = process.env['Q'];
        const arrow = async (a: number): Promise<void> => {}; const n = (1 + 2);
        export default class Foo<T> extends Bar {}
    ''')
    assert set(entities(r, "env_ref")) == {"DB_URL", "PORT", "HOST", "VITE_API", "Q"}
    assert set(entities(r, "import")) == {"multi", "fs"}
    assert set(entities(r, "function")) == {"arrow"} and set(entities(r, "class")) == {"Foo"}


def test_python_that_does_not_parse_still_gives_its_environment():
    r = run("old.py", "print 'x'\nos.environ['A']\n")
    assert set(entities(r, "env_ref")) == {"A"}


@pytest.mark.parametrize("name, extractor", [
    ("Dockerfile.prod", "DockerfileExtractor"), ("Dockerfile.md", None), ("dockerfile_utils.py", "PythonExtractor"),
    ("compose.prod.yaml", "DockerComposeExtractor"), ("compose_utils.py", "PythonExtractor"),
    ("composer.yaml", "YAMLExtractor"), (".env.local", "EnvFileExtractor"), ("prod.env", "EnvFileExtractor"),
    ("values-prod.yaml", "HelmValuesExtractor"), ("Jenkinsfile.release", "JenkinsfileExtractor"),
    ("terragrunt.hcl", "TerraformExtractor"), ("notes.txt", None),
])
def test_registry_does_not_misroute(name, extractor):
    found = get_extractor(Path("/x") / name)
    assert (type(found).__name__ if found else None) == extractor


# ---------------------------------------------------------------------------
# Helm templates.
# ---------------------------------------------------------------------------

@pytest.fixture
def render(tmp_path):
    """Render one template inside a small chart."""
    from textwrap import dedent
    from engram.extractors.helm_ext import chart_for_template, clear_chart_cache, render_template

    def run(template: str, values: str = "", helpers: str = "") -> str:
        clear_chart_cache()
        (tmp_path / "templates").mkdir(exist_ok=True)
        (tmp_path / "Chart.yaml").write_text("name: pay\nversion: 1.0.0\n")
        (tmp_path / "values.yaml").write_text(dedent(values))
        (tmp_path / "templates/_helpers.tpl").write_text(helpers)
        text = render_template(dedent(template), chart_for_template(tmp_path / "templates/x.yaml"))
        clear_chart_cache()
        return "\n".join(line for line in text.splitlines() if line.strip())
    return run


def test_helm_expressions(render):
    helpers = ('{{- define "n" -}}{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}'
               '{{- end -}}{{- define "full" -}}{{ printf "%s-%s" .Release.Name (include "n" .) }}{{- end -}}')
    assert render('a: {{ include "full" . }}', helpers=helpers) == "a: pay-pay"
    assert render("a: {{ .Values.x.y | default 5 | quote }}") == 'a: "5"'
    assert render("{{- range $k, $v := .Values.m }}\n{{ $k }}: {{ $v }}\n{{- end }}", "m: {a: 1, b: 2}\n") == "a: 1\nb: 2"
    assert render("a: {{ if eq .Values.k 1 }}x{{ else if eq .Values.k 2 }}y{{ else }}z{{ end }}", "k: 2\n") == "a: y"
    assert render("m: '{{`{{ $labels.job }}`}}'") == "m: '{{ $labels.job }}'"


def test_helm_block_that_is_off_by_default_is_still_read(render):
    template = """
        {{- if and .Values.a.enabled .Values.b.enabled }}
        {{- fail "not both" }}
        {{- else if .Values.a.enabled -}}
        {{- if .Values.deeper }}
        kind: Ingress
        labels:
          app: x
          {{- toYaml .Values.extra | nindent 2 }}
        {{- end }}
        {{- end }}
    """
    assert render(template, "a: {enabled: false}\nb: {enabled: false}\nextra: {}\n") == (
        "kind: Ingress\nlabels:\n  app: x")


def test_one_unreadable_line_does_not_lose_the_template(tmp_path):
    (tmp_path / "templates").mkdir()
    (tmp_path / "Chart.yaml").write_text("name: pay\n")
    path = tmp_path / "templates" / "svc.yaml"
    path.write_text("apiVersion: v1\nkind: Service\nmetadata:\n  name: {{ .Release.Name }}\n"
                    "  labels:\n    a: b\n    {{ nosuchfunction . }}\nspec: {type: ClusterIP}\n")
    result = get_extractor(path).extract(path, path.read_text())
    assert names(result) == ["pay"]
