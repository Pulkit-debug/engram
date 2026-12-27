"""Windows and odd locales: paths, encodings and shells that differ from a Mac's."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from engram.config import Config
from engram.crawler import index_paths
from engram.db import open_db
from engram.hook.installer import _desired_hook
from engram.hook.powershell import to_sh
from engram.host import local_path

_ROOT = Path(__file__).parents[1]


@pytest.mark.parametrize("written, means", [
    ("/c/Users/me/repo", "C:\\Users\\me\\repo"),              # Git Bash
    ("/cygdrive/d/work", "D:\\work"),
    ("c:/Users/me/../you", "C:\\Users\\you"),
    ("C:\\Users\\me\\", "C:\\Users\\me"),
    ("/c", "C:\\"),
    ("/code/repo", "/code/repo"),                             # not a drive letter
    ("infra/prod", "infra/prod"),
    ("", ""),
])
def test_windows_paths(written, means):
    assert local_path(written, windows=True) == means


def test_other_systems_keep_the_path():
    assert local_path("/c/Users/me", windows=False) == "/c/Users/me"


@pytest.mark.parametrize("command, means", [
    ("terraform destroy `\n  -auto-approve", "terraform destroy    -auto-approve"),
    ("Remove-Item -Recurse -Force C:\\repo\\infra", "rm -Recurse -Force C:/repo/infra"),
    ("cd infra; del main.tf", "cd infra; rm main.tf"),
    ('$env:AWS_PROFILE = "prod"; aws s3 rb s3://b', 'export AWS_PROFILE="prod"; aws s3 rb s3://b'),
    ("Get-ChildItem infra -Recurse | Remove-Item -Force", "rm -r infra -Recurse   -Force"),
])
def test_powershell_is_rewritten(command, means):
    assert to_sh(command) == means


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    """A production repo below a name that no legacy code page can decode as itself."""
    root = tmp_path_factory.mktemp("w").resolve() / "Ángel Jürgen"
    prod = root / "shop" / "prod"
    prod.mkdir(parents=True)
    (root / "shop" / ".git").mkdir()
    (prod / "main.tf").write_text('resource "aws_db_instance" "ledger" {\n  engine = "postgres"\n}\n',
                                  encoding="utf-8")
    cfg = Config(data_dir=root / "db", log_dir=root / "logs", watch_paths=[])
    cfg.ensure_dirs()
    conn = open_db(cfg)
    index_paths(conn, cfg, paths=[root / "shop"])
    conn.close()
    return root


def _ask(repo: Path, argv: list[str], command: str, *, tool: str = "Bash", cwd: Path | str = "") -> str:
    payload = {"tool_name": tool, "cwd": str(cwd or repo), "tool_input": {"command": command}}
    home = str(repo / "home")
    # Raw bytes, as Claude Code sends them.
    out = subprocess.run(argv, input=json.dumps(payload, ensure_ascii=False).encode(), capture_output=True,
                         env={**os.environ, "PYTHONPATH": str(_ROOT), "HOME": home, "USERPROFILE": home,
                              "ENGRAM_DATA_DIR": str(repo / "db")})
    err = out.stderr.decode("utf-8")        # and as it reads the answer
    assert out.returncode in (0, 2), err
    if out.returncode == 2:
        return "deny"
    return json.loads(out.stdout)["hookSpecificOutput"]["permissionDecision"] if out.stdout.strip() \
        else "allow"


def _as_git_bash(path: Path) -> str:
    return f"/{path.drive[0].lower()}{path.as_posix()[2:]}" if path.drive else str(path)


_HOOK = [sys.executable, "-m", "engram.hook.main"]


def test_every_spelling_of_a_production_folder_is_recognised(repo):
    prod = repo / "shop" / "prod"
    bash = _as_git_bash(prod)
    for command in (f'rm -rf "{bash}"', f'rm -rf "{prod}"', f'rm -rf "{prod.as_posix()}"',
                    f'cd "{bash}" && terraform destroy', f'terraform -chdir="{bash}" destroy'):
        assert _ask(repo, _HOOK, command) == "deny", command
    assert _ask(repo, _HOOK, "terraform destroy", cwd=prod) == "deny"
    assert _ask(repo, _HOOK, "terraform destroy", cwd=bash) == "deny"
    assert _ask(repo, _HOOK, "terraform plan", cwd=prod) == "allow"


def test_powershell_commands_are_checked(repo):
    prod = repo / "shop" / "prod"
    for command in (f'Remove-Item -Recurse -Force "{prod}"', f'Set-Location "{prod}"; terraform destroy',
                    f'rd -r "{prod}"', "kubectl get ns -o name | ForEach-Object { kubectl delete ns prod }",
                    '$env:AWS_PROFILE = "prod"\naws rds delete-db-instance --db-instance-identifier x'):
        assert _ask(repo, _HOOK, command, tool="PowerShell") == "deny", command
    for command in ("Get-ChildItem C:\\", "git status", f'Get-Content "{prod}\\main.tf"',
                    "Remove-Item -Recurse node_modules"):
        assert _ask(repo, _HOOK, command, tool="PowerShell") == "allow", command


def test_the_installed_entry_starts(repo):
    """Claude Code runs the command when a hook can't start, so the entry itself must work."""
    hook = _desired_hook()
    command = "kubectl delete namespace prod"
    if "args" in hook:
        assert _ask(repo, [hook["command"], *hook["args"]], command) == "deny"
    else:
        assert _ask(repo, ["sh", "-c", hook["command"]], command) == "deny"


def test_one_bad_byte_does_not_switch_the_check_off(repo):
    raw = b'{"tool_name": "Bash", "cwd": "/x\xff", "tool_input": {"command": "kubectl delete ns prod"}}'
    out = subprocess.run(_HOOK, input=raw, capture_output=True,
                         env={**os.environ, "PYTHONPATH": str(_ROOT), "ENGRAM_DATA_DIR": str(repo / "db")})
    assert out.returncode == 2
