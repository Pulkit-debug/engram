"""The contract of `engram assess`, which the agent skill and scripts depend on."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from engram.cli import cli

EXIT = {"proceed": 0, "confirm": 3, "block": 4}
KEYS = {"action", "risk_tier", "environment", "operation", "operation_class", "target",
        "namespace", "matched_by", "reasons", "dependents", "dependent_count", "also_removed",
        "also_removed_count", "resolved_resources", "incident_refs"}


@pytest.fixture()
def run(tmp_path, monkeypatch):
    monkeypatch.setenv("ENGRAM_DATA_DIR", str(tmp_path / "db"))
    monkeypatch.chdir(tmp_path)
    return lambda *args: CliRunner().invoke(cli, list(args))


@pytest.fixture()
def indexed(run, tmp_path):
    for env in ("prod", "staging"):
        (tmp_path / "infra" / env).mkdir(parents=True)
        (tmp_path / "infra" / env / "main.tf").write_text(
            f'resource "aws_db_instance" "{env}_db" {{\n}}\n'
            f'resource "aws_ecs_service" "{env}_api" {{\n'
            f'  depends_on = [aws_db_instance.{env}_db]\n}}\n', encoding="utf-8")
    assert run("index", "--path", str(tmp_path / "infra")).exit_code == 0
    return run


@pytest.mark.parametrize("args,action,tier", [
    (["terraform destroy", "prod_db"], "block", "red"),
    (["terraform destroy", "staging_db"], "confirm", "orange"),
    (["terraform destroy", "nobody-knows-this"], "confirm", "orange"),
    (["terraform apply", "prod_db"], "confirm", "red"),
    (["terraform plan", "prod_db"], "proceed", "green"),
    (["terraform destroy -target=aws_db_instance.prod_db"], "block", "red"),
    (["cd infra/prod && terraform destroy -auto-approve"], "block", "red"),
    (["ls -la"], "proceed", "green"),
])
def test_actions_and_exit_codes(indexed, args, action, tier):
    out = indexed("assess", "--json", *args)
    found = json.loads(out.stdout)
    assert (found["action"], found["risk_tier"], out.exit_code) == (action, tier, EXIT[action])
    assert set(found) == KEYS
    text = indexed("assess", *args)
    assert text.exit_code == EXIT[action] and text.output.startswith(action.upper())
    assert args[0] in text.output.splitlines()[0]


def test_dependents_are_named(indexed):
    found = json.loads(indexed("assess", "--json", "terraform destroy", "prod_db").stdout)
    assert [d["name"] for d in found["dependents"]] == ["prod_api"]
    assert found["dependents"][0]["file_path"].endswith("main.tf")
    assert "tf:aws_ecs_service prod_api" in indexed("assess", "terraform destroy", "prod_db").output


def test_parts_of_a_chart_are_counted_apart_from_its_dependents(run, tmp_path):
    chart = tmp_path / "infra" / "shop"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: shop\nversion: 1.0.0\n")
    for i in range(6):
        (chart / "templates" / f"s{i}.yaml").write_text(
            f"apiVersion: v1\nkind: Service\nmetadata:\n  name: shop-s{i}\n"
            "  labels:\n    chart: {{ .Chart.Name }}\n")
    assert run("index", "--path", str(tmp_path / "infra")).exit_code == 0
    out = run("assess", "--json", "helm uninstall shop")
    found = json.loads(out.stdout)
    # Six templates used to count as six dependents, and that alone meant "block".
    assert (found["action"], found["dependent_count"], found["also_removed_count"]) == \
        ("confirm", 0, 6)
    assert "Also removed: 6" in run("assess", "helm uninstall shop").output


def test_the_directory_decides_when_nothing_is_named(indexed, tmp_path, monkeypatch):
    assert indexed("assess", "terraform destroy", "--cwd", "infra/prod").exit_code == 4
    assert indexed("assess", "terraform destroy", "--cwd", "infra/staging").exit_code == 3
    monkeypatch.chdir(tmp_path / "infra" / "prod")
    assert indexed("assess", "terraform destroy").exit_code == 4


def test_namespace_option(run):
    assert run("assess", "kubectl delete deployment", "api", "-n", "prod").exit_code == 4
    assert run("assess", "kubectl delete deployment", "api", "-n", "staging").exit_code == 3
    assert run("assess", "kubectl delete deployment api", "--namespace", "prod").exit_code == 4


def test_without_an_index_it_still_answers(run, tmp_path):
    # It used to exit 1 with "No database", which a script reads as "not blocked".
    out = run("assess", "--json", "terraform destroy", "payments-prod-db")
    assert out.exit_code == 4
    assert any("no index yet" in r for r in json.loads(out.stdout)["reasons"])
    assert not (tmp_path / "db" / "engram.db").exists()


def test_errors_are_never_mistaken_for_an_answer(run):
    assert run("assess", "  ").exit_code == 2
    assert run("assess").exit_code == 2


def test_exit_codes_are_documented(run):
    text = run("assess", "--help").output
    assert all(f"{code}  {action}" in text for action, code in EXIT.items())


def test_output_is_plain_and_unwrapped_when_piped(indexed, tmp_path):
    """Names with brackets are not markup, and a long line is one line."""
    name = "[red]x[/red]" + "y" * 150
    # Read as UTF-8: that is what an agent does, whatever code page Windows uses.
    out = subprocess.run([sys.executable, "-m", "engram.cli", "assess", "terraform destroy", name],
                         capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])})
    assert out.returncode == 3 and name in out.stdout and "\x1b" not in out.stdout
