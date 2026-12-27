"""Assessments on six real repos, listed in tests/scenarios/*.yaml.

Skipped unless ENGRAM_BENCH_OUT names a directory that tests/benchmark_real_repos.sh filled.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent))
from _scenario_replay import connect, problems  # noqa: E402

_CASES = [
    pytest.param(path.stem, scen, id=f"{path.stem}::{scen['name']}")
    for path in sorted((Path(__file__).parent / "scenarios").glob("*.yaml"))
    for scen in yaml.safe_load(path.read_text(encoding="utf-8"))
]


@pytest.mark.parametrize("repo,scen", _CASES)
def test_scenario(repo: str, scen: dict) -> None:
    root = os.environ.get("ENGRAM_BENCH_OUT")
    if not root:
        pytest.skip("set ENGRAM_BENCH_OUT; see tests/benchmark_real_repos.sh")
    db = Path(root) / repo / "engram.db"
    assert db.exists(), f"{db} is missing: run tests/benchmark_real_repos.sh"
    conn = connect(db)
    try:
        assert problems(conn, scen) == []
    finally:
        conn.close()
