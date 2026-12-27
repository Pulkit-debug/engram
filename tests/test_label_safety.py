"""`engram label` edits production source files. Nothing here may be weakened to pass."""

from __future__ import annotations

import os
import sqlite3
import sys

import pytest
import yaml
from click.testing import CliRunner

from engram.crawler import content_hash
from engram.graph import (
    FileRow, ProjectRow, ResourceRow, resource_uid, upsert_file, upsert_project,
    upsert_resource, upsert_user_annotation,
)
from engram.output import annotate, source_edit
from engram.output.annotate import apply_plan, plan_annotations, unlabel_all
from engram.output.source_edit import OUR_TAGS, CannotEdit

DEPLOY = "apiVersion: apps/v1\nkind: Deployment\n"
DB = 'resource "aws_db_instance" "a" {\n'

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file semantics")


def index(conn, path, *resources, env="production"):
    """Record a file as `engram index` would. resources: (kind, name[, namespace[, env]])."""
    raw = path.read_bytes()
    upsert_project(conn, ProjectRow(path=str(path.parent), name="p"))
    upsert_file(conn, FileRow(
        path=str(path), project_path=str(path.parent), name=path.name, extension=path.suffix,
        size_bytes=len(raw), content_hash=content_hash(raw, path),
        modified_at="2026-01-01T00:00:00Z"))
    for kind, name, *rest in resources:
        ns = rest[0] if rest else ""
        upsert_resource(conn, ResourceRow(
            uid=resource_uid(kind, name, ns, str(path)), file_path=str(path), kind=kind,
            name=name, namespace=ns, environment=rest[1] if len(rest) > 1 else env))


def label(conn, *, dry_run=False):
    return apply_plan(conn, plan_annotations(conn), dry_run=dry_run)


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    return path


def reasons(result):
    return " | ".join(why for *_, why in result["skipped"])


# --- round trip -------------------------------------------------------------------

YAML_OK = {
    "plain": DEPLOY + "metadata:\n  name: a\n  labels:\n    app: a\nspec: {}\n",
    "no labels": DEPLOY + "metadata:\n  name: a\nspec:\n  template:\n    metadata:\n"
                          "      labels:\n        app: a\n",
    "labels elsewhere at the same indent": DEPLOY + "metadata:\n  name: a\nspec:\n  labels:\n"
                                                    "    x: y\n",
    "comments": "# top\n" + DEPLOY + "metadata: # m\n  # n\n  name: a # n\n  labels: # l\n"
                "    # first\n    app: 'a'   # q\n    # last\nspec: {}\n",
    "crlf": (DEPLOY + "metadata:\n  name: a\n  labels:\n    app: a\n").replace("\n", "\r\n"),
    "crlf, no labels": (DEPLOY + "metadata:\n  name: a\n").replace("\n", "\r\n"),
    "no final newline": DEPLOY + "metadata:\n  name: a\n  labels:\n    app: a",
    "no labels, no final newline": DEPLOY + "metadata:\n  name: a",
    "bom": "\ufeff" + DEPLOY + "metadata:\n  name: a\n  labels:\n    app: a\n",
    "flow labels": DEPLOY + "metadata:\n  name: a\n  labels: { app: a }\n",
    "empty flow labels": DEPLOY + "metadata:\n  name: a\n  labels: {}\n",
    "flow metadata": DEPLOY + "metadata: {name: a, labels: {app: a}}\n",
    "json": '{"apiVersion": "v1", "kind": "Deployment", '
            '"metadata": {"name": "a", "labels": {"app": "a"}}}\n',
    "one-space indent": DEPLOY + "metadata:\n name: a\n labels:\n  app: a\n",
    "wide indent": DEPLOY + "metadata:\n      name: a\n      labels:\n            app: a\n",
    "unicode": DEPLOY + "metadata:\n  name: a\n  annotations:\n    n: \"café ☃ 日本\"\n",
    "separator comments": "--- # one\n" + DEPLOY + "metadata:\n  name: a\n--- # two\n"
                          "a: 1\n...\n",
    "unused anchor": DEPLOY + "metadata: &m\n  name: a\n  labels: &l\n    app: a\n",
    "merge into labels": "x: &x {team: t}\n" + DEPLOY + "metadata:\n  name: a\n  labels:\n"
                         "    <<: *x\n    app: a\n",
}
HCL_OK = {
    "plain": DB + '  engine = "x"\n  tags = {\n    Name = "a"\n  }\n}\n',
    "no tags": DB + '  engine = "x"\n}\n',
    "no tags, blank line": DB + '  engine = "x"\n\n}\n',
    "no final newline": DB + '  engine = "x"\n}',
    "one-line tags": DB + '  tags   = { Name = "a" }\n}\n',
    "empty tags": DB + "  tags = {}\n}\n",
    "empty block": 'resource "aws_db_instance" "a" {}\n',
    "empty block with space": 'resource "aws_db_instance" "a" { }\n',
    "brace in a string": DB + '  tags = {\n    Name = "${var.x}-a"\n    B    = "}"\n  }\n}\n',
    "nested quotes": DB + '  tags = {\n    N = "${lookup(var.m, "k}", "{")}"\n  }\n}\n',
    "heredoc": DB + '  policy = <<-EOF\n    { "a": "}" "\n    tags = {\n    EOF\n'
               '  tags = {\n    Name = "a"\n  }\n}\n',
    "comments": DB + '  # tags = { x\n  /* } */\n  engine = "x" // }\n  tags = { # c\n    # d\n'
                '    Name = "a" # e\n  } # f\n}\n',
    "nested tags": 'resource "aws_db_instance" "a" {\n  root {\n    tags = {\n      N = "a"\n'
                   '    }\n  }\n  volume_tags = {\n    V = "1"\n  }\n}\n',
    "crlf": (DB + '  engine = "x"\n  tags = {\n    Name = "a"\n  }\n}\n').replace("\n", "\r\n"),
    "tabs": DB + '\tengine = "x"\n\ttags = {\n\t\tName = "a"\n\t}\n}\n',
    "commas": DB + '  tags = {\n    Name = "a",\n    Env  = "b",\n  }\n}\n',
    "bom": "\ufeff" + DB + '  engine = "x"\n}\n',
    "comment-only map": DB + '  tags = {\n    # Name = "a"\n  }\n}\n',
}


@pytest.mark.parametrize("case", YAML_OK)
def test_yaml_round_trip_is_byte_identical(tmp_db, tmp_path, case):
    path = write(tmp_path / "a.yaml", YAML_OK[case])
    before = path.read_bytes()
    index(tmp_db, path, ("k8s:Deployment", "a"))
    assert label(tmp_db)["changed"] == [str(path)]

    # Independent of the code under test: same data, plus our labels, nowhere else.
    old = list(yaml.safe_load_all(before.decode()))
    new = list(yaml.safe_load_all(path.read_bytes().decode()))
    doc = next(d for d in new if isinstance(d, dict) and d.get("kind") == "Deployment")
    ours = {k: doc["metadata"]["labels"].pop(k) for k in annotate.ENGRAM_LABEL_KEYS
            if k in doc["metadata"]["labels"]}
    assert ours == {"engram.io/environment": "production", "engram.io/risk-tier": "red",
                    "engram.io/blast-radius": "critical", "engram.io/managed-by": "engram"}
    was = next(d for d in old if isinstance(d, dict) and d.get("kind") == "Deployment")
    if not doc["metadata"]["labels"] and "labels" not in was["metadata"]:
        del doc["metadata"]["labels"]
    assert new == old

    assert unlabel_all(tmp_db, dry_run=False)["changed"] == [str(path)]
    assert path.read_bytes() == before


@pytest.mark.parametrize("case", HCL_OK)
def test_terraform_round_trip_is_byte_identical(tmp_db, tmp_path, case):
    path = write(tmp_path / "a.tf", HCL_OK[case])
    before = path.read_bytes()
    index(tmp_db, path, ("tf:aws_db_instance", "a"))
    assert label(tmp_db)["changed"] == [str(path)]
    after = path.read_bytes()
    assert after.count(b'"engram.io/risk-tier"') == 1
    if b"\r\n" in before:
        assert after.count(b"\n") == after.count(b"\r\n")
    unlabel_all(tmp_db, dry_run=False)
    assert path.read_bytes() == before


def test_labels_land_only_in_the_objects_own_metadata(tmp_db, tmp_path):
    path = write(tmp_path / "a.yaml", DEPLOY + (
        "metadata:\n  name: a\nspec:\n  selector:\n    matchLabels:\n      app: a\n"
        "  template:\n    metadata:\n      labels:\n        app: a\n"))
    index(tmp_db, path, ("k8s:Deployment", "a"))
    label(tmp_db)
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert doc["spec"]["selector"]["matchLabels"] == {"app": "a"}
    assert doc["spec"]["template"]["metadata"]["labels"] == {"app": "a"}


def test_each_document_gets_its_own_labels(tmp_db, tmp_path):
    # Every document in a file used to receive the union of all of them.
    path = write(tmp_path / "a.yaml", DEPLOY + "metadata:\n  name: a\n---\n"
                 "apiVersion: v1\nkind: Service\nmetadata:\n  name: b\n---\n"
                 "apiVersion: v1\nkind: Service\nmetadata:\n  name: c\n")
    index(tmp_db, path, ("k8s:Deployment", "a"), ("k8s:Service", "b", "", "staging"),
          ("k8s:Service", "c", "", ""))
    label(tmp_db)
    a, b, c = yaml.safe_load_all(path.read_text(encoding="utf-8"))
    assert a["metadata"]["labels"]["engram.io/risk-tier"] == "red"
    assert b["metadata"]["labels"]["engram.io/risk-tier"] == "orange"
    assert "labels" not in c["metadata"]


# --- what is left alone, and why --------------------------------------------------

REFUSED_YAML = {
    "anchor": (DEPLOY + "metadata:\n  name: a\n  labels: &l\n    app: a\nspec:\n  selector:\n"
               "    matchLabels: *l\n", "anchor"),
    "alias": (DEPLOY + "metadata:\n  name: a\n  annotations: &x\n    app: a\n  labels: *x\n",
              "anchor"),
    "shared metadata": (DEPLOY + "metadata: &m\n  name: a\nspec:\n  template:\n"
                        "    metadata: *m\n", "anchor"),
    "merged metadata": (DEPLOY + "x: &b {labels: {app: a}}\nmetadata:\n  <<: *b\n  name: a\n",
                        "merge"),
    "null labels": (DEPLOY + "metadata:\n  name: a\n  labels:\nspec: {}\n", "empty"),
    "labels twice": (DEPLOY + "metadata:\n  name: a\n  labels: {a: b}\n  labels: {c: d}\n",
                     "twice"),
    "helm": (DEPLOY + 'metadata:\n  name: a\n  labels:\n    app: "{{ .Values.x }}"\n', "template"),
    "sops": (DEPLOY + "metadata:\n  name: a\nsops:\n  mac: x\n", "SOPS"),
    "generated": ("# Code generated by x. DO NOT EDIT.\n" + DEPLOY + "metadata:\n  name: a\n",
                  "generated"),
    "helm output": ("---\n# Source: vault/templates/x.yaml\n" + DEPLOY + "metadata:\n  name: a\n",
                    "generated"),
    "client config": ("apiVersion: eksctl.io/v1alpha5\nkind: Deployment\nmetadata:\n  name: a\n",
                      "client tool"),
    "kustomize delete patch": (DEPLOY + "metadata:\n  name: a\n$patch: delete\n", "deletes"),
    "latin-1": ((DEPLOY + "metadata:\n  name: a # caf").encode() + b"\xe9\n", "UTF-8"),
    "not yaml": (DEPLOY + "metadata:\n  name: a\n  labels: [\n", "parse"),
}
REFUSED_HCL = {
    "merge": (DB + '  tags = merge(local.c, { Name = "a" })\n}\n', "expression"),
    "var": (DB + "  tags = var.tags\n}\n", "expression"),
    "local": (DB + "  tags = local.common\n}\n", "expression"),
    "for": (DB + "  tags = { for k, v in var.t : k => v }\n}\n", "expression"),
    "conditional": (DB + '  tags = var.x ? { a = "b" } : {}\n}\n', "expression"),
    "tags block": (DB + '  tags {\n    Name = "a"\n  }\n}\n', "block"),
    "dynamic tags": (DB + '  dynamic "tags" {\n    for_each = []\n    content {}\n  }\n}\n',
                     "block"),
    "one-line block": ('resource "aws_db_instance" "a" { engine = "x" }\n', "one line"),
    "blank map": (DB + "  tags = {\n  }\n}\n", "removed again"),
    "unbalanced": (DB + '  engine = "x"\n', "parse"),
    "open string": (DB + '  engine = "x\n}\n', "string"),
    "full": (DB + "  tags = {\n" + "".join(f'    t{i} = "x"\n' for i in range(48)) + "  }\n}\n",
             "limit"),
}


@pytest.mark.parametrize("case", REFUSED_YAML)
def test_uncertain_yaml_is_skipped_with_a_reason(tmp_db, tmp_path, case):
    content, why = REFUSED_YAML[case]
    path = write(tmp_path / "a.yaml", content)
    before = path.read_bytes()
    index(tmp_db, path, ("k8s:Deployment", "a"))
    result = label(tmp_db)
    assert path.read_bytes() == before and not result["changed"]
    assert why in reasons(result)


@pytest.mark.parametrize("case", REFUSED_HCL)
def test_uncertain_terraform_is_skipped_with_a_reason(tmp_db, tmp_path, case):
    content, why = REFUSED_HCL[case]
    path = write(tmp_path / "a.tf", content)
    before = path.read_bytes()
    index(tmp_db, path, ("tf:aws_db_instance", "a"))
    result = label(tmp_db)
    assert path.read_bytes() == before and not result["changed"]
    assert why in reasons(result)


@pytest.mark.parametrize("where", ["vendor/x", "node_modules/x", ".terraform/modules/x",
                                   "third_party", "pkg/testdata"])
def test_third_party_directories_are_never_edited(tmp_db, tmp_path, where):
    (tmp_path / ".git").mkdir()
    path = write(tmp_path / where / "a.yaml", YAML_OK["plain"])
    index(tmp_db, path, ("k8s:Deployment", "a"))
    assert not label(tmp_db)["changed"]


def test_a_checkout_that_lives_under_a_directory_called_vendor_is_fine(tmp_db, tmp_path):
    (tmp_path / "vendor" / "repo" / ".git").mkdir(parents=True)
    path = write(tmp_path / "vendor" / "repo" / "a.yaml", YAML_OK["plain"])
    index(tmp_db, path, ("k8s:Deployment", "a"))
    assert label(tmp_db)["changed"]


def test_submodules_and_bundled_charts_are_never_edited(tmp_db, tmp_path):
    write(tmp_path / "sub" / ".git", "gitdir: ../.git/modules/sub\n")
    write(tmp_path / "chart" / "Chart.yaml", "name: c\n")
    for path in (write(tmp_path / "sub" / "a.yaml", YAML_OK["plain"]),
                 write(tmp_path / "chart" / "charts" / "redis" / "a.yaml", YAML_OK["plain"])):
        index(tmp_db, path, ("k8s:Deployment", "a"))
    result = label(tmp_db)
    assert not result["changed"]
    assert "submodule" in reasons(result) and "subchart" in reasons(result)


def test_a_chart_template_without_placeholders_is_still_a_template(tmp_db, tmp_path):
    write(tmp_path / "shop" / "Chart.yaml", "apiVersion: v2\nname: shop\nversion: 1.0.0\n")
    path = write(tmp_path / "shop" / "templates" / "api" / "a.yaml", YAML_OK["plain"])
    loose = write(tmp_path / "templates" / "a.yaml", YAML_OK["plain"])  # no chart around it
    for p in (path, loose):
        index(tmp_db, p, ("k8s:Deployment", "a"))
    result = label(tmp_db)
    assert result["changed"] == [str(loose)] and "Helm template" in reasons(result)

    # An older version did label such files, so unlabel still has to clean them.
    path.write_text(YAML_OK["plain"].replace(
        "    app: a\n", '    app: a\n    engram.io/risk-tier: "red"\n'), encoding="utf-8")
    unlabel_all(tmp_db, dry_run=False)
    assert path.read_text(encoding="utf-8") == YAML_OK["plain"]


def test_a_file_changed_since_indexing_is_not_edited(tmp_db, tmp_path):
    path = write(tmp_path / "a.yaml", YAML_OK["plain"])
    index(tmp_db, path, ("k8s:Deployment", "a"))
    with path.open("ab") as f:
        f.write(b"# edited\n")
    before = path.read_bytes()
    result = label(tmp_db)
    assert "changed since it was indexed" in reasons(result)
    assert path.read_bytes() == before


def test_a_file_that_changes_during_the_edit_is_not_overwritten(tmp_db, tmp_path, monkeypatch):
    path = write(tmp_path / "a.yaml", YAML_OK["plain"])
    index(tmp_db, path, ("k8s:Deployment", "a"))
    real = annotate.read_source

    def read_then_someone_saves(fp):
        out = real(fp)
        path.write_bytes(b"someone else's work\n")
        return out

    monkeypatch.setattr(annotate, "read_source", read_then_someone_saves)
    assert "changed while" in reasons(label(tmp_db))
    assert path.read_bytes() == b"someone else's work\n"


@posix_only
def test_symlinks_and_hard_links_are_left_alone(tmp_db, tmp_path):
    real = write(tmp_path / "elsewhere" / "real.yaml", YAML_OK["plain"])
    link = tmp_path / "link.yaml"
    link.symlink_to(real)
    index(tmp_db, link, ("k8s:Deployment", "a"))
    assert "symlink" in reasons(label(tmp_db))
    assert link.is_symlink() and real.read_text() == YAML_OK["plain"]

    os.link(real, tmp_path / "hard.yaml")
    index(tmp_db, tmp_path / "hard.yaml", ("k8s:Deployment", "a"))
    assert "hard-linked" in reasons(label(tmp_db))


@posix_only
def test_mode_is_kept_and_read_only_is_respected(tmp_db, tmp_path):
    path = write(tmp_path / "a.yaml", YAML_OK["plain"])
    path.chmod(0o640)
    index(tmp_db, path, ("k8s:Deployment", "a"))
    label(tmp_db)
    assert path.stat().st_mode & 0o777 == 0o640

    locked = write(tmp_path / "b.yaml", YAML_OK["plain"])
    locked.chmod(0o444)
    index(tmp_db, locked, ("k8s:Deployment", "a"))
    if not os.access(locked, os.W_OK):  # root can write anyway
        assert "read-only" in reasons(label(tmp_db))
        assert locked.read_text() == YAML_OK["plain"]


def test_a_failed_write_leaves_the_original_and_no_litter(tmp_db, tmp_path, monkeypatch):
    path = write(tmp_path / "a.yaml", YAML_OK["plain"])
    index(tmp_db, path, ("k8s:Deployment", "a"))

    def full_disk(*_):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(source_edit.os, "replace", full_disk)
    result = label(tmp_db)
    assert result["errors"] == [(str(path), "No space left on device")]
    assert path.read_text() == YAML_OK["plain"]
    assert [p.name for p in tmp_path.iterdir() if "engram-tmp" in p.name] == []


def test_dry_run_writes_nothing_and_agrees_with_apply(tmp_db, tmp_path):
    good = write(tmp_path / "a.yaml", YAML_OK["plain"])
    bad = write(tmp_path / "b.yaml", REFUSED_YAML["anchor"][0])
    for p in (good, bad):
        index(tmp_db, p, ("k8s:Deployment", "a"))
    dry = label(tmp_db, dry_run=True)
    assert good.read_text() == YAML_OK["plain"]
    assert not tmp_db.execute("SELECT 1 FROM annotation").fetchall()
    wet = label(tmp_db)
    assert dry["changed"] == wet["changed"] and dry["skipped"] == wet["skipped"]


# --- what the labels say ----------------------------------------------------------

def test_unknown_environment_gets_no_label(tmp_db, tmp_path):
    # It used to be labelled `blast-radius: low`, which nobody had established.
    path = write(tmp_path / "a.yaml", YAML_OK["plain"])
    index(tmp_db, path, ("k8s:Deployment", "a"), env="")
    plan = plan_annotations(tmp_db)
    assert not plan.ops and plan.skipped[0][2] == "environment unknown"


def test_the_environment_a_person_set_wins(tmp_db, tmp_path):
    path = write(tmp_path / "a.yaml", YAML_OK["plain"])
    index(tmp_db, path, ("k8s:Deployment", "a"), env="dev")
    upsert_user_annotation(tmp_db, target_uid=resource_uid("k8s:Deployment", "a", "", str(path)),
                           key="environment", value="production")
    assert plan_annotations(tmp_db).ops[0].labels["engram.io/risk-tier"] == "red"


@pytest.mark.parametrize("raw,value", [
    ("Prod EU/West (blue)", "prod-eu-west-blue"), ("x" * 80, "x" * 63), ('a"\n}', "a"),
    ("${var.env}", None), ("---", None),
])
def test_values_always_satisfy_kubernetes_and_cloud_rules(tmp_db, tmp_path, raw, value):
    path = write(tmp_path / "a.yaml", YAML_OK["plain"])
    index(tmp_db, path, ("k8s:Deployment", "a"), env=raw)
    ops = plan_annotations(tmp_db).ops
    assert (ops[0].labels["engram.io/environment"] if ops else None) == value


@pytest.mark.parametrize("tf_type,arg,key", [
    ("aws_db_instance", "tags", "engram.io/risk-tier"),
    ("azurerm_resource_group", "tags", "engram-risk-tier"),   # no slash in Azure tag names
    ("google_storage_bucket", "labels", "engram-risk-tier"),  # no dot or slash in GCP keys
    ("google_container_cluster", "resource_labels", "engram-risk-tier"),
])
def test_each_cloud_gets_the_argument_and_keys_it_accepts(tmp_db, tmp_path, tf_type, arg, key):
    path = write(tmp_path / "a.tf", f'resource "{tf_type}" "a" {{\n  name = "a"\n}}\n')
    before = path.read_bytes()
    index(tmp_db, path, (f"tf:{tf_type}", "a"))
    label(tmp_db)
    text = path.read_text(encoding="utf-8")
    assert f"  {arg} = {{\n" in text and f'"{key}"' in text
    unlabel_all(tmp_db, dry_run=False)
    assert path.read_bytes() == before


def test_network_tags_of_a_gcp_instance_are_not_touched(tmp_db, tmp_path):
    path = write(tmp_path / "a.tf", 'resource "google_compute_instance" "a" {\n'
                                    '  tags = ["web"]\n}\n')
    index(tmp_db, path, ("tf:google_compute_instance", "a"))
    label(tmp_db)
    assert '  tags = ["web"]\n' in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("tf_type", [
    "aws_autoscaling_group", "aws_launch_configuration", "aws_lambda_layer_version",
    "aws_cloudwatch_dashboard", "azurerm_subnet", "azurerm_storage_container",
    "google_compute_network", "google_compute_subnetwork", "google_sql_database_instance",
    "google_container_node_pool", "google_cloud_run_service",
])
def test_types_without_a_tags_map_are_not_on_the_list(tf_type):
    from engram.output.tf_taggable import is_taggable
    assert not is_taggable(f"tf:{tf_type}")[0]


def test_discovered_cluster_objects_have_no_file_to_label(tmp_db):
    upsert_project(tmp_db, ProjectRow(path="", name="cloud"))
    upsert_file(tmp_db, FileRow(path="kubectl://prod/ns", project_path="", name="x",
                                modified_at="2026-01-01T00:00:00Z"))
    upsert_resource(tmp_db, ResourceRow(uid="u", file_path="kubectl://prod/ns", name="a",
                                        kind="k8s:Deployment", environment="production"))
    assert not plan_annotations(tmp_db).ops
    assert unlabel_all(tmp_db)["errors"] == []


# --- repeated runs and later edits ------------------------------------------------

def test_a_second_run_changes_nothing_and_a_new_value_replaces_the_old(tmp_db, tmp_path):
    path = write(tmp_path / "a.tf", HCL_OK["plain"])
    index(tmp_db, path, ("tf:aws_db_instance", "a"))
    label(tmp_db)
    once = path.read_bytes()
    assert label(tmp_db)["noop"] == [str(path)] and path.read_bytes() == once
    tmp_db.execute("UPDATE resource SET environment = 'staging'")
    label(tmp_db)
    text = path.read_text(encoding="utf-8")
    assert text.count("risk-tier") == 1 and '"orange"' in text
    unlabel_all(tmp_db, dry_run=False)
    assert path.read_text(encoding="utf-8") == HCL_OK["plain"]


def test_labelling_does_not_look_like_a_change_to_the_index(tmp_db, tmp_path):
    path = write(tmp_path / "a.yaml", YAML_OK["plain"])
    index(tmp_db, path, ("k8s:Deployment", "a"))
    for step in (label, lambda c: unlabel_all(c, dry_run=False)):
        step(tmp_db)
        stored = tmp_db.execute("SELECT content_hash FROM file").fetchone()[0]
        assert stored == content_hash(path.read_bytes(), path)


def test_unlabel_keeps_what_the_user_added_since(tmp_db, tmp_path):
    path = write(tmp_path / "a.yaml", YAML_OK["no labels"])
    index(tmp_db, path, ("k8s:Deployment", "a"))
    label(tmp_db)
    text = path.read_text(encoding="utf-8")
    text = text.replace('    engram.io/risk-tier: "red"\n',
                        '    engram.io/risk-tier: "red"\n    team: x # mine\n')
    path.write_text(text + "# more\n", encoding="utf-8")
    unlabel_all(tmp_db, dry_run=False)
    assert path.read_text(encoding="utf-8") == YAML_OK["no labels"].replace(
        "metadata:\n  name: a\nspec", "metadata:\n  labels:\n    team: x # mine\n  name: a\nspec",
        1) + "# more\n"


def test_unlabel_works_without_any_record(tmp_db, tmp_path):
    """After `engram clear`, a rename, or on a teammate's clone. This used to do nothing
    and then forget the labels had ever existed."""
    path = write(tmp_path / "a.tf", HCL_OK["no tags"])
    index(tmp_db, path, ("tf:aws_db_instance", "a"))
    label(tmp_db)
    tmp_db.execute("DELETE FROM annotation")
    tmp_db.execute("DELETE FROM resource")
    index(tmp_db, path, ("tf:aws_db_instance", "renamed"))
    assert unlabel_all(tmp_db, dry_run=False)["changed"] == [str(path)]
    assert path.read_text(encoding="utf-8") == HCL_OK["no tags"]


def test_unlabel_removes_what_older_versions_wrote(tmp_db, tmp_path):
    path = write(tmp_path / "a.tf", DB + '  tags = {\n    Name = "a"\n'
                 '    "engram.io/managed-by" = "engram"\n    "engram.io/risk-tier" = "red"\n  }\n}\n')
    index(tmp_db, path, ("tf:aws_db_instance", "a"))
    unlabel_all(tmp_db, dry_run=False)
    assert path.read_text(encoding="utf-8") == DB + '  tags = {\n    Name = "a"\n  }\n}\n'


def test_unlabel_points_at_labels_in_places_it_does_not_manage(tmp_db, tmp_path):
    path = write(tmp_path / "a.yaml", DEPLOY + 'metadata:\n  name: a\nspec:\n  labels:\n'
                 '    engram.io/risk-tier: "red"\n')
    before = path.read_bytes()
    index(tmp_db, path, ("k8s:Deployment", "a"))
    assert "line 7" in reasons(unlabel_all(tmp_db, dry_run=False))
    assert path.read_bytes() == before


def test_unlabel_keeps_the_record_of_files_it_could_not_clean(tmp_db, tmp_path):
    paths = [write(tmp_path / n, YAML_OK["plain"]) for n in ("a.yaml", "b.yaml")]
    for p in paths:
        index(tmp_db, p, ("k8s:Deployment", "a"))
    label(tmp_db)
    paths[0].unlink()
    result = unlabel_all(tmp_db, dry_run=False)
    assert [p for p, _ in result["errors"]] == [str(paths[0])]
    left = {r[0] for r in tmp_db.execute("SELECT target_id FROM annotation")}
    assert left == {resource_uid("k8s:Deployment", "a", "", str(paths[0]))}


def test_the_final_check_catches_an_edit_that_leaks(monkeypatch):
    from engram.output import hcl_tags, yaml_labels
    leak = DEPLOY + ('metadata:\n  name: a\nspec:\n  selector:\n    matchLabels:\n'
                     '      engram.io/risk-tier: "red"\n')
    clean = DEPLOY + "metadata:\n  name: a\nspec:\n  selector:\n    matchLabels: {}\n"
    with pytest.raises(CannotEdit):
        yaml_labels.check(clean, leak, {})
    with pytest.raises(CannotEdit):
        hcl_tags.check(DB + '  a = "1"\n}\n', DB + '  a = "2"\n}\n', {})


# --- command line -----------------------------------------------------------------

def test_cli_round_trip(tmp_path, monkeypatch):
    from engram.cli import cli
    monkeypatch.setenv("ENGRAM_DATA_DIR", str(tmp_path / "db"))
    # Brackets are rich markup, and long paths used to wrap at 80 columns when piped.
    repo = tmp_path / "[slug]" / ("long" * 15) / "prod"
    path = write(repo / "a.yaml", DEPLOY + "metadata:\n  name: a\n  namespace: prod\n")
    before = path.read_bytes()
    run = CliRunner().invoke
    assert run(cli, ["index", "--path", str(tmp_path / "[slug]")]).exit_code == 0
    dry = run(cli, ["label", "--diff"])
    assert dry.exit_code == 0 and str(path) in dry.output and "Nothing was written" in dry.output
    assert '+    engram.io/risk-tier: "red"' in dry.output
    assert path.read_bytes() == before
    assert "Labelled 1 resource(s)" in run(cli, ["label", "--apply"]).output

    # The hash label leaves behind has to be the one the real crawler computes, or the
    # next label would refuse the file as changed.
    def stored():
        with sqlite3.connect(tmp_path / "db" / "engram.db") as conn:
            return conn.execute("SELECT content_hash FROM file").fetchall()
    ours = stored()
    assert run(cli, ["index", "--force", "--path", str(tmp_path / "[slug]")]).exit_code == 0
    assert stored() == ours
    assert any(k.encode() in path.read_bytes() for k in OUR_TAGS)
    out = run(cli, ["unlabel", "--apply"])
    assert str(path) in out.output and path.read_bytes() == before
