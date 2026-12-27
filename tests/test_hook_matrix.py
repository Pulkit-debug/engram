"""What the hook answers for ~200 real command shapes, and that it survives anything.

tests/data/hook_matrix.tsv is the contract. When the hook gets a command wrong,
add the line there first.
"""

from __future__ import annotations

import io
import json
import random
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import engram.hook.main as hookmain
from engram.config import Config
from engram.crawler import index_paths
from engram.db import open_db
from engram.hook.classifier import classify_all
from engram.hook.shell import ShellParseError, parse

_MATRIX = Path(__file__).parent / "data" / "hook_matrix.tsv"
_CASES = [line.split("\t") for line in _MATRIX.read_text(encoding="utf-8").splitlines()
          if line.strip() and not line.startswith("# ")]

_FILES = {
    "fixture/.git/HEAD": "ref: refs/heads/main\n",
    "fixture/infra/prod/main.tf": (
        'resource "aws_db_instance" "datatalks_prod_db" {\n'
        '  identifier = "datatalks-prod-db"\n  tags = { Environment = "production" }\n}\n'
        'resource "aws_ecs_service" "payments" {\n  name = "payments"\n'
        '  depends_on = [aws_db_instance.datatalks_prod_db]\n}\n'),
    "fixture/infra/staging/main.tf": (
        'resource "aws_db_instance" "staging_db" {\n'
        '  identifier = "staging-db"\n  tags = { Environment = "staging" }\n}\n'),
    "fixture/infra/prod/k8s/payments-deployment.yaml": (
        "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: payments\n"
        "  namespace: prod\n  labels: {environment: production}\n"),
    "fixture/infra/prod/chart/Chart.yaml": "apiVersion: v2\nname: payments-chart\nversion: 1.0.0\n",
    "fixture/services/payments/docker-compose.yml": (
        "services:\n  payments:\n    build: .\n    depends_on: [db]\n  db:\n    image: postgres:15\n"),
    "fixture2/webapp/.git/HEAD": "ref: refs/heads/main\n",
    # Same service names as production, on a laptop.
    "fixture2/webapp/docker-compose.yml": (
        "services:\n  payments: {image: node, depends_on: [db]}\n"
        "  orders: {image: node, depends_on: [db]}\n  db: {image: 'postgres:15'}\n"),
    "fixture2/webapp/.terraform/modules/x/main.tf": 'resource "x" "y" {}\n',
    "fixture2/webapp/dist/app.js": "1\n",
    # Never indexed: only names, paths and what is on disk can help here.
    "fixture2/unindexed/.git/HEAD": "ref: refs/heads/main\n",
    "fixture2/unindexed/envs/prod/main.tf": 'resource "aws_vpc" "v" {}\n',
    "fixture2/unindexed/envs/prod/terraform.tfstate": "{}\n",
    "fixture2/unindexed/envs/dev/main.tf": 'resource "aws_vpc" "v" {}\n',
    "fixture2/scripts/teardown.sh": '#!/bin/bash\nset -e\ncd "$1"\nterraform destroy -auto-approve\n',
    "fixture2/scripts/ci.sh": "#!/bin/bash\nnpm ci\nnpm test\n",
}


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    root = tmp_path_factory.mktemp("work").resolve()
    for name, text in _FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    cfg = Config(data_dir=root / "db", log_dir=root / "logs", watch_paths=[])
    cfg.ensure_dirs()
    conn = open_db(cfg)
    index_paths(conn, cfg, paths=[root / "fixture", root / "fixture2" / "webapp"])
    conn.close()
    return root


@pytest.fixture()
def ask_hook(tree, monkeypatch, capsys):
    # No kubeconfig, AWS profile or docker context of whoever runs the tests.
    monkeypatch.setenv("HOME", str(tree / "home"))
    monkeypatch.setenv("USERPROFILE", str(tree / "home"))
    monkeypatch.setenv("ENGRAM_DATA_DIR", str(tree / "db"))
    for name in ("KUBECONFIG", "AWS_PROFILE", "AWS_VAULT", "TF_WORKSPACE", "DOCKER_HOST",
                 "DOCKER_CONTEXT", "CLOUDSDK_CORE_PROJECT", "ENGRAM_HOOK_ALLOW",
                 "ENGRAM_HOOK_STRICT"):
        monkeypatch.delenv(name, raising=False)

    def run(command: str, cwd: str = "") -> str:
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                   "cwd": str(tree / cwd), "tool_input": {"command": command}}
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        code = hookmain.run()
        out = capsys.readouterr().out
        # Anything but 0 or 2 makes Claude Code run the command.
        assert code in (0, 2)
        if code == 2:
            return "deny"
        return json.loads(out)["hookSpecificOutput"]["permissionDecision"] if out.strip() else "allow"

    return run


@pytest.mark.skipif(sys.platform == "win32", reason="the matrix uses POSIX paths")
@pytest.mark.parametrize("case", _CASES, ids=[f"{c[0]}:{c[1][:60]}" for c in _CASES])
def test_matrix(ask_hook, case):
    want, command = case[0], case[1].encode().decode("unicode_escape")
    assert ask_hook(command, case[2] if len(case) > 2 else "") in want.split("|")


def test_kube_context_decides_an_unnamed_cluster(ask_hook, tree, monkeypatch):
    for context, want in (("prod-eu", "deny"), ("minikube", "ask"), ("kind-prod", "ask")):
        config = tree / f"kube-{context}"
        config.write_text(f"apiVersion: v1\ncurrent-context: {context}\n", encoding="utf-8")
        monkeypatch.setenv("KUBECONFIG", str(config))
        assert ask_hook("kubectl delete deployment widget") == want, context


def test_ambient_aws_profile(ask_hook, monkeypatch):
    command = "aws rds delete-db-instance --db-instance-identifier foo"
    assert ask_hook(command) == "ask"
    monkeypatch.setenv("AWS_PROFILE", "acme-prod")
    assert ask_hook(command) == "deny"
    # What the command says beats what the shell was started with.
    assert ask_hook(command + " --profile dev") == "ask"


def test_terraform_workspace_file(ask_hook, tree):
    where = tree / "fixture2" / "ws"
    (where / ".terraform").mkdir(parents=True, exist_ok=True)
    (where / "main.tf").write_text('resource "aws_vpc" "v" {}\n', encoding="utf-8")
    (where / ".terraform" / "environment").write_text("production", encoding="utf-8")
    assert ask_hook("terraform destroy", "fixture2/ws") == "deny"


_WRAPS = [
    "{}", "sudo {}", "sudo -E -u ops {}", "env A=1 {}", "timeout 5m {}", "nohup {} &", "time {}",
    "true && {}", "false || {}", "ls; {}", "ls | {}", "({})", "{{ {}; }}", "echo $({})", "echo `{}`",
    "if true; then {}; fi", "for i in 1 2; do {}; done", "bash -c '{}'", 'sh -ec "{}"', "eval '{}'",
    "ls\n{}", "{} > out.txt 2>&1", "X=1 {}", "# note\n{}", "bash <<EOF\n{}\nEOF", "command {}",
    "! {}", "set -e; {}", "{} \\\n  --wait=false",
]


# These run a program, so they can't come before `{`, `(`, `if`, `!`, `time` or a comment.
_NEEDS_PROGRAM = ("sudo", "env", "timeout", "nohup", "command", "X=1")


def _is_valid_shell(command: str) -> bool:
    return subprocess.run(["bash", "-n", "-c", command], capture_output=True).returncode == 0


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="needs bash")
def test_wrapping_never_hides_a_destructive_command(ask_hook):
    rng = random.Random(7)
    tried = set()
    for _ in range(400):
        command = "kubectl delete namespace prod"
        for wrap in rng.sample(_WRAPS, rng.randint(1, 3)):
            # Quoting inside quoting needs escaping a person would write; skip those.
            if ("'" in wrap and "'" in command) or ('"' in wrap and '"' in command) or \
                    ("`" in wrap and "`" in command) or ("\n" in command and "'" in wrap) or \
                    ("#" in wrap and "\n" not in wrap) or ("EOF" in command) or \
                    ("&" in command.rstrip()[-1:]):
                continue
            if wrap.startswith(_NEEDS_PROGRAM) and \
                    not re.match(r"(?:kubectl|bash|sh|sudo|env|timeout|command) ", command):
                continue
            command = wrap.format(command)
        if command not in tried and _is_valid_shell(command):
            tried.add(command)
            assert ask_hook(command) == "deny", command
    assert len(tried) > 150


def test_mentioning_a_command_is_not_running_it(ask_hook):
    for command in ("echo 'terraform destroy'", 'git commit -m "terraform destroy"',
                    "cat <<'EOF' > x\nkubectl delete ns prod\nEOF", "# kubectl delete ns prod",
                    "grep 'kubectl delete ns prod' README.md", "echo hi > 'kubectl delete ns prod'"):
        assert ask_hook(command) == "allow", command


def test_reader_survives_garbage():
    rng = random.Random(11)
    parts = ["terraform", "destroy", "kubectl", "delete", "-n", "'", '"', "`", "$(", ")", "(", "\\",
             "\n", "|", "&&", ";", "<<EOF", "EOF", "${", "}", ">", "<", "&", "#", "é", "\x00", "-",
             "--", "=", "rm", "-rf", "/", "aws", "helm", "docker", "sudo", "xargs", "bash", "-c",
             "$((", "))", "<<<", "for", "do", "done", "{"]
    for _ in range(4000):
        text = "".join(rng.choice(parts) + rng.choice(["", " "]) for _ in range(rng.randint(1, 14)))
        try:
            parse(text, "/tmp")
        except ShellParseError:
            pass
        classify_all(text, "/tmp")     # must never raise


def test_engram_failure_asks_only_about_destructive(ask_hook, monkeypatch, tree):
    monkeypatch.setattr(hookmain, "_assess", lambda *a: 1 / 0)
    assert ask_hook("kubectl delete deployment x") == "ask"
    assert ask_hook("kubectl apply -f x.yaml") == "allow"
    monkeypatch.setenv("ENGRAM_HOOK_STRICT", "1")
    assert ask_hook("kubectl apply -f x.yaml") == "deny"


def test_override_is_logged_and_does_not_look_like_an_incident(ask_hook, monkeypatch, tree):
    monkeypatch.setenv("ENGRAM_HOOK_ALLOW", "orange")
    assert ask_hook("kubectl delete ns prod") == "deny"
    monkeypatch.setenv("ENGRAM_HOOK_ALLOW", "red")
    assert ask_hook("kubectl delete ns prod") == "allow"
    conn = open_db(Config(data_dir=tree / "db", log_dir=tree / "logs"))
    assert conn.execute("SELECT count(*) FROM memory WHERE source='hook-override'").fetchone()[0]
    from engram.safety.blast_radius import assess
    assert not assess(conn, "kubectl delete namespace", "prod").incident_refs
    conn.close()
