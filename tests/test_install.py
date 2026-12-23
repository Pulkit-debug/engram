"""The installer must write to the files each client really reads, and leave other settings alone."""

from __future__ import annotations

import json
import tomllib

import pytest

from engram import install as inst


@pytest.fixture(autouse=True)
def fake_home(tmp_path, monkeypatch):
    monkeypatch.setattr(inst, "_home", lambda: tmp_path)
    return tmp_path


def test_claude_code_uses_user_config_and_keeps_other_settings(fake_home):
    cfg = fake_home / ".claude.json"
    cfg.write_text(json.dumps({"theme": "dark", "mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")

    assert inst.install("claude-code")["action"] == "created"
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["theme"] == "dark"
    assert set(data["mcpServers"]) == {"other", "engram"}

    assert inst.install("claude-code")["action"] == "unchanged"
    assert inst.uninstall("claude-code")["action"] == "removed"
    assert set(json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"]) == {"other"}


def test_codex_toml_block_is_added_replaced_and_removed(fake_home):
    cfg = fake_home / ".codex" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text('model = "m"\n\n[mcp_servers.engram]\ncommand = "old"\nargs = []\n\n[mcp_servers.other]\ncommand = "x"\n',
                   encoding="utf-8")

    assert inst.install("codex")["action"] == "updated"
    data = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert data["model"] == "m"
    assert data["mcp_servers"]["other"]["command"] == "x"
    assert data["mcp_servers"]["engram"]["command"] != "old"

    assert inst.install("codex")["action"] == "unchanged"
    assert inst.uninstall("codex")["action"] == "removed"
    assert "engram" not in tomllib.loads(cfg.read_text(encoding="utf-8"))["mcp_servers"]


def test_dry_run_writes_nothing(fake_home):
    for result in inst.install_all(dry_run=True):
        assert result["action"] == "created"
    assert list(fake_home.iterdir()) == []


def test_invalid_config_is_left_alone(fake_home):
    cfg = fake_home / ".claude.json"
    cfg.write_text("{broken", encoding="utf-8")
    assert "error" in inst.install("claude-code")
    assert cfg.read_text(encoding="utf-8") == "{broken"
