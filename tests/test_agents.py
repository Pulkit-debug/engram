"""The hook in every coding agent: what is installed, what they send, what they get back."""

from __future__ import annotations

import json
import os
import subprocess

import pytest
from click.testing import CliRunner

from engram import config
from engram.cli import cli
from engram.hook import installer
from engram.hook.main import run as run_hook

AGENTS = ["claude-code", "codex", "copilot", "cursor"]
FILES = {"claude-code": ".claude/settings.json", "codex": ".codex/hooks.json",
         "copilot": ".copilot/hooks/engram.json", "cursor": ".cursor/hooks.json"}
OURS = {"claude-code": "engram-hook", "codex": "--agent codex", "copilot": "--agent copilot",
        "cursor": "--agent cursor"}


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "a home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    for name in ("CODEX_HOME", "COPILOT_HOME", "ENGRAM_HOOK_ALLOW", "ENGRAM_HOOK_STRICT"):
        monkeypatch.delenv(name, raising=False)
    # These two are fixed when the module is first imported.
    monkeypatch.setattr(config, "_USER_CONFIG_DIR", home / ".engram")
    monkeypatch.setattr(config, "_USER_CONFIG_FILE", home / ".engram" / "config.yaml")
    monkeypatch.setenv("ENGRAM_DATA_DIR", str(home / "data"))
    monkeypatch.setattr(installer.shutil, "which", lambda name: None)
    return home


def engram(*args):
    result = CliRunner().invoke(cli, list(args))
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    return result


# --- installing ------------------------------------------------------------------------------

@pytest.mark.parametrize("agent", AGENTS)
def test_install_is_idempotent_and_undone_without_a_trace(home, agent):
    path = home / FILES[agent]
    assert installer.install_hook(agent)["action"] == "created"
    first = path.read_text(encoding="utf-8")
    assert OURS[agent] in " ".join(first.replace("\\\\", "/").replace("'", "").split()) or os.name == "nt"
    assert installer.install_hook(agent)["action"] == "unchanged"
    assert path.read_text(encoding="utf-8") == first
    assert installer.uninstall_hook(agent)["action"] == "removed"
    assert not path.exists() or "engram" not in path.read_text(encoding="utf-8")
    assert installer.uninstall_hook(agent)["action"] == "noop"


@pytest.mark.parametrize("agent", ["claude-code", "codex", "cursor"])
def test_other_hooks_and_settings_stay(home, agent):
    path = home / FILES[agent]
    path.parent.mkdir(parents=True)
    event = "beforeShellExecution" if agent == "cursor" else "PreToolUse"
    theirs = {"command": "./my-hook"} if agent == "cursor" else \
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "./my-hook"}]}
    before = {"theme": "dark", "hooks": {event: [theirs], "Stop": [{"hooks": []}]}}
    path.write_text(json.dumps(before), encoding="utf-8")
    installer.install_hook(agent)
    during = json.loads(path.read_text(encoding="utf-8"))
    assert during["theme"] == "dark" and during["hooks"][event][0] == theirs
    assert len(during["hooks"][event]) == 2
    installer.uninstall_hook(agent)
    after = json.loads(path.read_text(encoding="utf-8"))
    after.pop("version", None)
    assert after == before


@pytest.mark.parametrize("agent", AGENTS)
def test_an_older_entry_is_replaced_not_doubled(home, agent):
    installer.install_hook(agent)
    path = home / FILES[agent]
    text = path.read_text(encoding="utf-8")
    config = json.loads(text)
    event = "beforeShellExecution" if agent == "cursor" else "PreToolUse"
    entry = config["hooks"][event][0]
    hook = entry["hooks"][0] if "hooks" in entry else entry
    old = "/old/venv/bin/engram-hook" + ("" if agent == "claude-code" else f" --agent {agent}")
    hook.pop("args", None)
    hook["bash" if agent == "copilot" else "command"] = old
    path.write_text(json.dumps(config), encoding="utf-8")
    assert "refresh" in installer.hook_state(agent)
    assert installer.install_hook(agent)["action"] == "updated"
    assert path.read_text(encoding="utf-8") == text


@pytest.mark.parametrize("hook, ours", [
    ({"command": "C:/Python/Scripts/engram-hook.EXE", "args": []}, True),       # as Windows spells it
    ({"command": "C:/Python/python.exe", "args": ["-m", "engram.hook.main"]}, True),
    ({"command": "'/a b/engram-hook' --agent codex"}, True),
    ({"command": '"C:\\a b\\engram-hook.EXE" --agent codex'}, True),
    ({"command": "& 'C:\\a b\\engram-hook.EXE' '--agent' 'cursor'"}, True),
    ({"bash": "/x/engram-hook --agent copilot", "powershell": "& '/x/engram-hook' '--agent' 'copilot'"}, True),
    ({"command": "engram hook"}, True),
    ({"command": "./my-hook"}, False),
    ({"command": "engram-hook-wrapper.sh"}, False),
    ({"command": "/opt/audit --agent codex"}, False),
    ({"prompt": "is this safe?"}, False),
    ("engram-hook", False),
])
def test_our_own_entry_is_recognised(hook, ours):
    assert installer._is_ours(hook) is ours


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("content", ["{broken", "[]", '{"hooks": []}'])
def test_a_file_we_do_not_understand_is_left_alone(home, agent, content):
    path = home / FILES[agent]
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    assert "error" in installer.install_hook(agent)
    assert path.read_text(encoding="utf-8") == content


@pytest.mark.parametrize("agent", AGENTS)
def test_the_installed_entry_starts_and_stops_a_production_delete(home, agent):
    """Started through a shell, from a home folder with a space in it, as the agent does."""
    installer.install_hook(agent)
    assert installer.test_hook(agent) == ""
    assert installer.hook_state(agent) == ""


def test_a_hook_that_does_not_start_is_reported(home, monkeypatch):
    monkeypatch.setattr(installer, "_argv", lambda agent: [str(home / "gone" / "engram-hook")])
    (home / ".codex").mkdir()
    result = engram("hook-install")
    assert result.exit_code == 1 and "does not start" in result.output


def test_install_all_takes_the_agents_that_are_there(home):
    assert engram("hook-install").exit_code == 1            # none
    for folder in (".codex", ".cursor"):
        (home / folder).mkdir()
    dry = engram("hook-install", "--dry-run")
    assert dry.exit_code == 0 and not (home / FILES["codex"]).exists()
    result = engram("hook-install")
    assert result.exit_code == 0, result.output
    assert "trust the Engram hook" in result.output         # Codex skips it until then
    assert [(home / FILES[a]).exists() for a in AGENTS] == [False, True, False, True]
    assert "Removed from Codex" in engram("hook-uninstall").output
    assert "Nothing to remove" in engram("hook-uninstall").output


def test_diagnose_says_what_is_and_is_not_protected(home):
    (home / ".claude").mkdir()
    before = engram("diagnose")
    assert before.exit_code == 1 and "Claude Code: not protected" in before.output
    (home / "code").mkdir()
    (home / "code" / "main.tf").write_text('resource "aws_s3_bucket" "a" {}\n', encoding="utf-8")
    assert engram("init", "--path", str(home / "code")).exit_code == 0
    engram("hook-install")
    after = engram("diagnose")
    assert after.exit_code == 0, after.output
    assert "every shell command is checked" in after.output and "Everything works" in after.output


def test_diagnose_knows_the_claude_code_plugin(home):
    (home / ".claude").mkdir()
    settings = home / ".claude" / "settings.json"
    settings.write_text('{"enabledPlugins": {"engram@engram": false}}', encoding="utf-8")
    assert "not protected" in installer.hook_state("claude-code")
    settings.write_text('{"enabledPlugins": {"engram@engram": true}}', encoding="utf-8")
    assert installer.hook_state("claude-code") == ""


# --- what each agent sends and gets back -------------------------------------------------------

def ask(monkeypatch, capsys, agent, command, **env):
    """(verdict, text) as the agent would understand the answer."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": "/work/shop",
               "tool_input": {"command": command}}
    if agent == "cursor":
        payload = {"hook_event_name": "beforeShellExecution", "command": command, "cwd": "",
                   "workspace_roots": ["/work/shop"], "sandbox": False}
    monkeypatch.setattr("engram.hook.main._read_stdin", lambda: json.dumps(payload))
    code = run_hook(agent)
    out, err = capsys.readouterr()
    if code == 2:
        return "deny", err
    assert code == 0
    if not out.strip():
        return "allow", ""
    answer = json.loads(out)                                # exactly one JSON object
    if agent == "cursor":
        assert set(answer) == {"permission", "user_message", "agent_message"}
        return answer["permission"], answer["user_message"]
    if agent == "copilot":
        return answer["permissionDecision"], answer["permissionDecisionReason"]
    answer = answer["hookSpecificOutput"]
    assert answer["hookEventName"] == "PreToolUse"
    return answer["permissionDecision"], answer["permissionDecisionReason"]


@pytest.mark.parametrize("agent", AGENTS)
def test_each_agent_gets_an_answer_it_acts_on(home, monkeypatch, capsys, agent):
    verdict, why = ask(monkeypatch, capsys, agent, "kubectl delete deployment payments -n prod")
    assert verdict == "deny" and "BLOCKED" in why and "PRODUCTION" in why
    assert ask(monkeypatch, capsys, agent, "kubectl get pods -n prod") == ("allow", "")
    assert ask(monkeypatch, capsys, agent, "ls -la") == ("allow", "")
    verdict, why = ask(monkeypatch, capsys, agent, "terraform destroy")
    # Codex runs the command when a hook says "ask".
    assert verdict == ("deny" if agent == "codex" else "ask") and "CONFIRM" in why


@pytest.mark.parametrize("command, level", [("terraform destroy", "orange"),
                                            ("kubectl scale deploy/web --replicas=1 -n prod", "red")])
def test_codex_is_told_an_override_that_works(home, monkeypatch, capsys, command, level):
    verdict, why = ask(monkeypatch, capsys, "codex", command)
    assert verdict == "deny" and f"ENGRAM_HOOK_ALLOW={level}" in why
    assert ask(monkeypatch, capsys, "codex", command, ENGRAM_HOOK_ALLOW=level)[0] == "allow"


@pytest.mark.parametrize("agent", AGENTS)
def test_when_engram_breaks_a_delete_still_does_not_run_unseen(home, monkeypatch, capsys, agent):
    monkeypatch.setattr("engram.hook.main._assess", lambda *a: 1 / 0)
    verdict, why = ask(monkeypatch, capsys, agent, "terraform destroy")
    assert verdict in ("ask", "deny") and "could not check" in why
    assert ask(monkeypatch, capsys, agent, "terraform apply")[0] == "allow"
    assert ask(monkeypatch, capsys, agent, "terraform apply", ENGRAM_HOOK_STRICT="1")[0] == "deny"


@pytest.mark.parametrize("agent", AGENTS)
def test_when_the_command_cannot_be_read_its_words_decide(home, monkeypatch, capsys, agent):
    monkeypatch.setattr("engram.hook.classifier.classify_all", lambda *a: 1 / 0)
    for command in ("kubectl -n x delete ns prod", "docker exec db psql -c 'DROP TABLE a'"):
        verdict, why = ask(monkeypatch, capsys, agent, command)
        assert verdict in ("ask", "deny") and "could not read" in why
    assert ask(monkeypatch, capsys, agent, "npm test")[0] == "allow"


# --- the log -----------------------------------------------------------------------------------

def test_log_records_what_was_stopped_but_not_the_command_line(home, monkeypatch, capsys):
    assert "Nothing yet" in engram("log").output
    ask(monkeypatch, capsys, "codex", "kubectl delete deployment payments -n prod --token=hunter2hunter2")
    ask(monkeypatch, capsys, "cursor", "terraform destroy")
    ask(monkeypatch, capsys, "cursor", "kubectl get pods")
    ask(monkeypatch, capsys, "copilot", "kubectl delete ns prod", ENGRAM_HOOK_ALLOW="red")
    path = home / "data" / "decisions.jsonl"
    assert "hunter2" not in path.read_text(encoding="utf-8")
    if os.name != "nt":
        assert path.stat().st_mode & 0o077 == 0
    rows = [json.loads(line) for line in engram("log", "--json").output.splitlines()]
    assert [(r["agent"], r["action"]) for r in rows] == [
        ("codex", "block"), ("cursor", "confirm"), ("copilot", "overridden")]
    text = engram("log").output
    assert "1 blocked, 1 asked, 1 let through" in text


def test_log_survives_damage_and_stays_small(home, monkeypatch, capsys):
    from engram.hook import journal

    (home / "data").mkdir(exist_ok=True)
    path = home / "data" / "decisions.jsonl"
    path.write_text("not json\n[1]\n{}\n", encoding="utf-8")
    monkeypatch.setattr(journal, "_MAX_BYTES", 2000)
    for _ in range(30):
        assert ask(monkeypatch, capsys, "claude-code", "kubectl delete ns prod")[0] == "deny"
    assert path.stat().st_size < 2600
    assert "blocked" in engram("log").output
    path.unlink()
    path.mkdir()                                            # cannot be written: same answer
    assert ask(monkeypatch, capsys, "claude-code", "kubectl delete ns prod")[0] == "deny"


# --- everyday commands ---------------------------------------------------------------------------

@pytest.mark.parametrize("command, verdict", [
    ("docker compose down", "allow"),
    ("docker-compose down --remove-orphans", "allow"),
    ("docker compose rm -f web", "allow"),
    ("docker -H unix:///var/run/docker.sock compose down", "allow"),
    ("docker rmi app:old", "allow"),
    ("docker image prune -af", "allow"),
    ("docker network rm testnet", "allow"),
    ("docker compose exec db psql -U postgres -c 'DROP DATABASE test'", "allow"),
    ("docker exec db sh -c 'redis-cli flushall'", "allow"),
    ("docker compose down -v", "ask"),
    ("docker rm -f test-db", "ask"),                    # its data may be nowhere else
    ("docker volume rm pgdata", "ask"),
    ("docker system prune -af --volumes", "ask"),
    ("docker exec web rm -rf /data", "ask"),
    ("docker exec app psql -h db.acme.example -c 'DROP DATABASE shop'", "ask"),
    ("docker -H ssh://web1 rmi app:old", "ask"),
    ("ssh web1 docker rmi app:old", "ask"),
    ("docker exec prod-db psql -c 'DROP DATABASE shop'", "deny"),
    ("docker compose -f compose.staging.yml down", "ask"),
    ("docker -H ssh://web1 compose down", "ask"),
    ("docker --context web1 compose down", "ask"),
    ("DOCKER_HOST=tcp://10.0.0.4:2375 docker compose down", "ask"),
    ("ssh deploy@web1 'cd /srv && docker compose down'", "ask"),
    ("docker compose -p shop-prod down", "deny"),
    ("cd deploy/production && docker compose down", "deny"),
])
def test_daily_docker_work_is_not_worth_a_question(home, monkeypatch, capsys, command, verdict):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setenv("DOCKER_CONTEXT", "default")
    assert ask(monkeypatch, capsys, "claude-code", command)[0] == verdict


@pytest.mark.parametrize("command, verdict", [
    # Taking the safety off is as bad as the delete it allows.
    ("aws rds modify-db-instance --db-instance-identifier orders-prod --no-deletion-protection", "deny"),
    ("aws s3api put-bucket-versioning --bucket acme-prod --versioning-configuration Status=Suspended", "deny"),
    # On another machine, whichever way it is reached.
    ("gcloud compute ssh db-prod --command 'rm -rf /var/lib/postgresql'", "deny"),
    ("aws ssm start-session --target i-0abc --parameters 'command=[\"systemctl status\"]'", "allow"),
    ("az rest --method delete --url https://management.azure.com/subscriptions/x/resourceGroups/prod", "deny"),
    ("gh repo delete acme/shop --yes", "ask"),
    ("mkfs.ext4 /dev/sdb1", "ask"),
    ("zfs destroy tank/prod", "deny"),
    ("crontab -r", "ask"),
    ("kafka-topics.sh --bootstrap-server kafka-prod:9092 --delete --topic orders", "deny"),
    # Writes a local file.
    ("kustomize create --resources deployment.yaml --namespace prod", "allow"),
    ("kustomize build overlays/prod | kubectl delete -f -", "ask"),
    # Inside a container, where the options after its name belong to the inner command.
    ("docker exec -it -u root db psql -h prod-db.acme.example -c 'DROP TABLE orders'", "deny"),
    ("docker run --rm -it amazon/aws-cli:2 rds delete-db-instance --db-instance-identifier shop-prod", "deny"),
    ("docker run --rm -v $PWD:/w -w /w hashicorp/terraform:1.9 destroy -auto-approve", "ask"),
    ("docker compose run --rm --entrypoint kubectl tools delete ns prod", "deny"),
    ("kubectl exec -n tools shell-0 -- aws rds delete-db-instance --db-instance-identifier shop-prod", "deny"),
    ("docker exec -itu postgres prod-db dropdb shop", "deny"),
    ("docker exec -uroot prod-db dropdb shop", "deny"),
    ("kubectl exec -itc shell prod-db-0 -- dropdb shop", "deny"),
    ("docker exec tools ssh root@prod-1 rm -rf /srv", "deny"),
    ("docker run --rm -p 8080:80 -e A=1 nginx", "allow"),
    ("docker run --rm node:20 sh -c 'rm -rf /tmp/x && npm test'", "allow"),
    ("docker exec web ls -la", "allow"),
    ("docker exec web", "allow"),
    # Asking how is not doing.
    ("terraform destroy --help", "allow"),
    ("aws rds delete-db-instance help", "allow"),
])
def test_wider_coverage_end_to_end(home, monkeypatch, capsys, command, verdict):
    monkeypatch.chdir(home)
    assert ask(monkeypatch, capsys, "claude-code", command)[0] == verdict


# --- the demo ------------------------------------------------------------------------------------

def test_demo_gives_the_same_answers_everywhere_and_leaves_nothing(home, monkeypatch):
    """Not even a visitor's own local cluster, or production profile, may sway it."""
    from engram.demo import run_demo

    (home / ".kube").mkdir()
    (home / ".kube" / "config").write_text("current-context: minikube\n", encoding="utf-8")
    monkeypatch.setenv("AWS_PROFILE", "staging")
    monkeypatch.setenv("DOCKER_HOST", "ssh://prod")
    before = dict(os.environ)
    assert [s.action for s in run_demo()] == ["proceed", "proceed", "confirm", *["block"] * 4]
    assert dict(os.environ) == before
    result = engram("demo")
    assert result.exit_code == 0 and "BLOCKED" in result.output
    assert sorted(p.name for p in home.iterdir()) == [".kube"]


def test_the_picture_in_the_readme_is_the_real_output(home, tmp_path):
    from pathlib import Path

    from engram.demo import run_demo, save_picture

    save_picture(run_demo(), str(tmp_path / "demo.svg"))
    committed = Path(__file__).parent.parent / "docs" / "demo.svg"
    assert (tmp_path / "demo.svg").read_text(encoding="utf-8").split() == \
        committed.read_text(encoding="utf-8").split(), "run: engram demo --svg docs/demo.svg"


def test_the_package_runs_the_way_the_agents_start_it(home):
    """`python -m engram.hook.main --agent cursor`, the fallback without the script."""
    import sys

    out = subprocess.run([sys.executable, "-m", "engram.hook.main", "--agent", "cursor"],
                         input=json.dumps({"hook_event_name": "beforeShellExecution", "cwd": str(home),
                                           "command": "kubectl delete ns prod"}).encode(),
                         capture_output=True, timeout=60)
    assert out.returncode == 0 and json.loads(out.stdout)["permission"] == "deny"
