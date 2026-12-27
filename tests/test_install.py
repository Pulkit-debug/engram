"""Setting Engram up: client configs, ~/.engram/config.yaml, and `engram init`.

The installer must write to the files each client really reads, and leave
everything else in them exactly as it was.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from engram import config as config_module
from engram import install as inst
from engram.cli import cli
from engram.config import ConfigError, add_watch_paths, load_config

JSON_CLIENTS = ["claude-code", "cursor", "cline", "cline-cli"]


@pytest.fixture(autouse=True)
def fake_home(tmp_path, monkeypatch):
    monkeypatch.setattr(inst, "_home", lambda: tmp_path)
    monkeypatch.setattr(config_module, "_USER_CONFIG_DIR", tmp_path / ".engram")
    monkeypatch.setattr(config_module, "_USER_CONFIG_FILE", tmp_path / ".engram" / "config.yaml")
    monkeypatch.setenv("ENGRAM_DATA_DIR", str(tmp_path / ".engram" / "data"))
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "CLINE_MCP_SETTINGS_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))  # no real client can be found
    return tmp_path


def _path(target: str) -> Path:
    path = inst._resolve_paths()[target].config_path
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


# --- the usual cases ------------------------------------------------------------

def test_claude_code_uses_user_config_and_keeps_other_settings(fake_home):
    cfg = fake_home / ".claude.json"
    cfg.write_text(json.dumps({"theme": "dark", "mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")

    assert inst.install("claude-code")["action"] == "created"
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["theme"] == "dark"
    assert set(data["mcpServers"]) == {"other", "engram"}
    assert data["mcpServers"]["engram"]["type"] == "stdio"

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
    for target in inst._resolve_paths():
        assert inst.install(target, dry_run=True)["action"] == "created"
    assert list(fake_home.iterdir()) == []


def test_invalid_config_is_left_alone(fake_home):
    cfg = fake_home / ".claude.json"
    cfg.write_text("{broken", encoding="utf-8")
    assert "error" in inst.install("claude-code")
    assert cfg.read_text(encoding="utf-8") == "{broken"


# --- only clients that are there --------------------------------------------------

def test_all_touches_only_installed_clients(fake_home):
    (fake_home / ".cursor").mkdir()
    before = {p for p in fake_home.rglob("*")}
    actions = {r["target"]: r["action"] for r in inst.install_all()}
    assert actions == {"claude-code": "skipped", "cursor": "created", "cline": "skipped",
                       "cline-cli": "skipped", "codex": "skipped"}
    assert {p for p in fake_home.rglob("*")} - before == {fake_home / ".cursor" / "mcp.json"}


def test_all_says_what_it_skipped(fake_home):
    result = CliRunner().invoke(cli, ["mcp", "install", "--target", "all"])
    assert result.exit_code == 0
    assert result.output.count("skipped: ") == 5 and "No supported client found" in result.output


def test_naming_a_client_creates_its_config_but_says_it_is_missing(fake_home):
    result = inst.install("cursor")
    assert result["action"] == "created" and "not seem to be installed" in result["note"]


def test_client_config_directories_can_be_moved(fake_home, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake_home / "work claude"))
    monkeypatch.setenv("CODEX_HOME", str(fake_home / "cx"))
    paths = {n: s.config_path for n, s in inst._resolve_paths().items()}
    assert paths["claude-code"] == fake_home / "work claude" / ".claude.json"
    assert paths["codex"] == fake_home / "cx" / "config.toml"


# --- the file survives --------------------------------------------------------------

JSON_FILES = {
    "none of ours": '{\n  "theme": "dark"\n}\n',
    "other server": '{\n  "mcpServers": {\n    "other": {"command": "x", "args": ["a", "b"]}\n  },\n  "z": 1\n}\n',
    "empty servers": '{\n  "mcpServers": {},\n  "z": 1\n}\n',
    "tabs": '{\n\t"mcpServers": {\n\t\t"other": {\n\t\t\t"command": "x"\n\t\t}\n\t}\n}',
    "one line": '{"a": [1, 2,3], "mcpServers":{"o":{"command":"x"}}}',
    "crlf": '{\r\n    "mcpServers": {\r\n        "other": {"command": "x"}\r\n    }\r\n}\r\n',
    "bom": '\ufeff{\n  "mcpServers": {"other": {"command": "x"}}\n}\n',
    "unicode and escapes": '{\n  "näme": "\\u00e9 {\\"}",\n  "mcpServers": {"数据": {"command": "a\\\\b"}}\n}\n',
}


@pytest.mark.parametrize("target", JSON_CLIENTS)
@pytest.mark.parametrize("before", JSON_FILES.values(), ids=JSON_FILES.keys())
def test_json_uninstall_restores_the_file_byte_for_byte(target, before):
    cfg = _path(target)
    cfg.write_bytes(before.encode())
    assert inst.install(target)["action"] == "created"
    text = cfg.read_bytes().decode()
    assert text.startswith("\ufeff") == before.startswith("\ufeff")
    assert ("\r\n" in before) == ("\r\n" in text) and (("\r\n" not in before) or "\n" not in text.replace("\r\n", ""))
    assert "engram" in json.loads(text.removeprefix("\ufeff"))["mcpServers"]
    assert inst.uninstall(target)["action"] == "removed"
    assert cfg.read_bytes().decode() == before


TOML_FILES = {
    "settings": 'model = "m"\n',
    "tables": '# mine\nmodel = "m"\n\n[mcp_servers.other]\ncommand = "x"\n\n[tui]\ntheme = "x"\n',
    "crlf": 'model = "m"\r\n\r\n[tui]\r\ntheme = "x"\r\n',
    "bom": '\ufeffmodel = "m"\n',
    "text that looks like a table": 'notes = """\n[mcp_servers.fake]\ncommand = "no"\n"""\n',
}


@pytest.mark.parametrize("before", TOML_FILES.values(), ids=TOML_FILES.keys())
def test_toml_uninstall_restores_the_file_byte_for_byte(before):
    cfg = _path("codex")
    cfg.write_bytes(before.encode())
    assert inst.install("codex")["action"] == "created"
    assert "engram" in tomllib.loads(cfg.read_bytes().decode().removeprefix("\ufeff"))["mcp_servers"]
    assert inst.uninstall("codex")["action"] == "removed"
    assert cfg.read_bytes().decode() == before


def test_reinstall_keeps_what_the_user_added_to_our_entry():
    cfg = _path("claude-code")
    cfg.write_text(json.dumps({"mcpServers": {"engram": {
        "command": "/old", "args": ["serve"], "env": {"ENGRAM_DATA_DIR": "/data"}}}}), encoding="utf-8")
    assert inst.install("claude-code")["action"] == "updated"
    entry = json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"]["engram"]
    assert entry["env"] == {"ENGRAM_DATA_DIR": "/data"} and entry["command"] != "/old"

    cfg = _path("codex")
    cfg.write_text('[mcp_servers."engram"] # mine\r\nstartup_timeout_sec = 30\r\ncommand = "/old"\r\n\r\n'
                   '[mcp_servers.engram.env]\r\nENGRAM_DATA_DIR = "/data"\r\n\r\n# about the next one\r\n'
                   '[mcp_servers.other]\r\ncommand = "x"\r\n', encoding="utf-8", newline="")
    assert inst.install("codex")["action"] == "updated"
    entry = tomllib.loads(cfg.read_text(encoding="utf-8"))["mcp_servers"]["engram"]
    assert entry["env"] == {"ENGRAM_DATA_DIR": "/data"} and entry["startup_timeout_sec"] == 30
    assert entry["command"] != "/old"
    assert inst.uninstall("codex")["action"] == "removed"
    assert cfg.read_bytes().decode() == '# about the next one\r\n[mcp_servers.other]\r\ncommand = "x"\r\n'


@pytest.mark.parametrize("text", ['mcp_servers = { engram = { command = "x" } }\n', 'mcp_servers.engram.command = "x"\n'])
def test_toml_written_another_way_is_refused_not_broken(text):
    cfg = _path("codex")
    cfg.write_text(text, encoding="utf-8")
    assert "by hand" in inst.install("codex")["error"]
    assert "by hand" in inst.uninstall("codex")["error"]
    assert cfg.read_text(encoding="utf-8") == text


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_symlinked_config_stays_a_symlink(fake_home):
    real = fake_home / "dotfiles" / "claude.json"
    real.parent.mkdir()
    real.write_text("{}", encoding="utf-8")
    real.chmod(0o600)
    link = fake_home / ".claude.json"
    link.symlink_to(real)
    inst.install("claude-code")
    assert link.is_symlink() and "engram" in real.read_text(encoding="utf-8")
    assert real.stat().st_mode & 0o777 == 0o600


def test_paths_with_spaces_quotes_and_unicode_survive(monkeypatch):
    command = 'C:\\Program Files\\Ünï "x" 🚀\\engram-mcp.exe'
    monkeypatch.setattr(inst, "_engram_entry", lambda: {"command": command, "args": []})
    inst.install("codex")
    inst.install("cursor")
    assert tomllib.loads(_path("codex").read_text(encoding="utf-8"))["mcp_servers"]["engram"]["command"] == command
    assert json.loads(_path("cursor").read_text(encoding="utf-8"))["mcpServers"]["engram"]["command"] == command


def test_the_entry_starts_this_installation(fake_home, monkeypatch):
    other = fake_home / "bin" / "engram-mcp"
    other.parent.mkdir()
    other.write_text("#!/bin/sh\n")
    other.chmod(0o755)
    entry = inst._engram_entry()
    assert entry["command"] != str(other)
    done = subprocess.run([entry["command"], *entry["args"]], input="", capture_output=True, text=True,
                          timeout=30, env={**os.environ, "HOME": str(fake_home)})
    assert done.returncode == 0 and done.stdout == ""


# --- config.yaml ------------------------------------------------------------------

def _config(text: str | bytes) -> Path:
    path = config_module._USER_CONFIG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    return path


def test_config_written_for_an_older_version_still_loads(fake_home):
    _config("embeddings_enabled: true\nembedding_model: x\nembedding_dim: 384\nchunk_size: 1000\n"
            f"chunk_overlap: 200\nmax_file_size_kb: 7\nwatch_paths:\n  - {json.dumps(str(fake_home))}\n")
    cfg = load_config()
    assert cfg.max_file_size_kb == 7 and cfg.watch_paths == [fake_home.resolve()]


@pytest.mark.parametrize("text, where", [
    ("watch_paths: [a\nx: y: z\n", "line"), ("\tx: 1\n", "line 1"), ("just text\n", "key: value"),
    ("- a\n- b\n", "key: value"), (b"signing_key: \xff\xfe\n", "UTF-8"),
])
def test_a_broken_config_is_one_clear_message(text, where):
    _config(text)
    with pytest.raises(ConfigError, match=where):
        load_config()
    for command in (["status"], ["index"], ["diagnose"], ["init"]):
        result = CliRunner().invoke(cli, command)
        assert result.exit_code == 1 and "config.yaml" in result.output
        assert "Traceback" not in result.output


@pytest.mark.parametrize("text", ["", "# only a comment\n", "watch_paths:\n", "\ufeffwatch_paths: []\r\n"])
def test_empty_configs_are_fine(text):
    _config(text)
    assert load_config().watch_paths == []


def test_config_is_utf8_whatever_the_locale(fake_home):
    (fake_home / "Projekte Ü").mkdir()
    _config(f"watch_paths: [{json.dumps(str(fake_home / 'Projekte Ü'), ensure_ascii=False)}]\n")
    code = "from engram import config as c; import sys, pathlib; print(c.load_config(pathlib.Path(sys.argv[1])).watch_paths[0].is_dir())"
    out = subprocess.run([sys.executable, "-X", "utf8=0", "-c", code, str(config_module._USER_CONFIG_FILE)],
                         env={**os.environ, "LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "HOME": str(fake_home)},
                         cwd=Path(__file__).parent.parent, capture_output=True, text=True)
    assert out.stdout.strip() == "True", out.stderr


@pytest.mark.parametrize("before, kept", [
    ("", []), ("watch_paths: []\n", []), ("watch_paths:\n", []),
    ("# top\nwatch_paths:   # inline\n  - ~/old   # why\n\n# after\nmax_file_size_kb: 9\n", ["# top", "# after", "max_file_size_kb: 9"]),
    ("signing_key: s\nwatch_paths: [/gone/one, \"/gone/two\"]  # tail\nx: 1", ["signing_key: s", "# tail", "x: 1"]),
])
def test_adding_a_watch_path_keeps_the_rest_of_the_file(fake_home, before, kept):
    path = _config(before)
    old = [str(p) for p in config_module._as_list((yaml.safe_load(before) or {}).get("watch_paths"))]
    new = fake_home / ("my code # ünï" if os.name == "nt" else "my code: ünï")
    new.mkdir()
    assert add_watch_paths([new]) == [str(new.resolve())]
    assert add_watch_paths([new, new]) == []
    text = path.read_text(encoding="utf-8")
    assert yaml.safe_load(text)["watch_paths"] == old + [str(new.resolve())]
    assert all(k in text for k in kept)
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700


# --- engram init ------------------------------------------------------------------

def test_plain_init_asks_nothing_and_says_what_to_do_next():
    result = CliRunner().invoke(cli, ["init"], input="")
    assert result.exit_code == 0, result.output
    for step in ("engram init --path", "engram mcp install --target all", "engram hook-install"):
        assert step in result.output
    assert load_config().db_path.exists() and config_module._USER_CONFIG_FILE.exists()


def test_init_with_paths_saves_and_indexes_them(fake_home):
    for name in ("one", "two words"):
        repo = fake_home / name
        (repo / ".git").mkdir(parents=True)
        (repo / "compose.yaml").write_text(f"services:\n  svc-{name[:3]}:\n    image: redis:7\n", encoding="utf-8")
    result = CliRunner().invoke(cli, ["init", "-p", str(fake_home / "one"), "-p", str(fake_home / "two words")])
    assert result.exit_code == 0, result.output
    assert "engram init --path" not in result.output
    cfg = load_config()
    assert [p.name for p in cfg.watch_paths] == ["one", "two words"]
    from engram.db import open_db
    found = {r[0] for r in open_db(cfg).execute("SELECT name FROM resource WHERE kind = 'compose:service'")}
    assert found == {"svc-one", "svc-two"}


def test_diagnose_points_out_missing_watch_paths(fake_home):
    _config(f"watch_paths: [{json.dumps(str(fake_home / 'gone'))}]\n")
    result = CliRunner().invoke(cli, ["diagnose"])
    assert result.exit_code == 0 and "(missing)" in result.output


@pytest.mark.skipif(sys.platform == "win32", reason="uses a shell script as the other install")
def test_hook_install_ignores_another_engram_on_path(tmp_path, monkeypatch):
    """An older engram earlier on PATH was wired up instead of the one being run."""
    from engram.hook import installer

    ours, other = tmp_path / "ours", tmp_path / "other"
    for folder in (ours, other):
        folder.mkdir()
        for name in ("engram", "engram-hook", "python"):
            (folder / name).write_text("#!/bin/sh\n", encoding="utf-8")
            (folder / name).chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(ours / "python"))
    monkeypatch.setenv("PATH", str(other))
    assert installer._desired_hook()["command"] == str(ours / "engram-hook")
    (ours / "engram-hook").unlink()
    assert "engram.hook.main" in installer._desired_hook()["command"]
