"""The version and the command names are written in several files. Keep them true."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import engram

ROOT = Path(__file__).parent.parent
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def _json(name: str) -> dict:
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def test_versions_agree():
    server = _json("server.json")
    assert {engram.__version__, _json("plugin/.claude-plugin/plugin.json")["version"],
            server["version"], server["packages"][0]["version"]} == {PROJECT["version"]}


def test_uvx_can_start_the_server_by_package_name():
    # `uvx engram-devops` runs the script named like the package.
    assert PROJECT["scripts"][PROJECT["name"]] == PROJECT["scripts"]["engram-mcp"]


def test_registry_marker_matches():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert re.search(rf"mcp-name: {re.escape(_json('server.json')['name'])}\s", readme)


def test_skill_frontmatter_and_links():
    import yaml

    skill = ROOT / "plugin/skills/infra-blast-radius/SKILL.md"
    text = skill.read_text(encoding="utf-8")
    meta = yaml.safe_load(text.split("---")[1])
    assert meta["name"] == skill.parent.name
    assert re.fullmatch(r"[a-z0-9-]{1,64}", meta["name"])
    assert 0 < len(meta["description"]) <= 1024
    for link in re.findall(r"\]\((?!http)([^)]+)\)", text):
        assert (skill.parent / link).is_file(), link


def test_skill_only_uses_commands_that_exist():
    from engram.cli import cli

    folder = ROOT / "plugin/skills/infra-blast-radius"
    text = "".join(p.read_text(encoding="utf-8") for p in folder.rglob("*.md"))
    used = set(re.findall(r"(?m)(?:^|`)engram ([a-z][a-z-]+)", text))
    assert used and used <= set(cli.commands), used - set(cli.commands)
