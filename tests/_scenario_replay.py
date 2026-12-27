"""Replay a scenario file against an indexed database.

Each scenario is a mapping:

  name: destroy_postgres
  operation: kubectl delete deployment
  target: postgres             # optional: without it, operation is a whole command
  expected_action: confirm     # proceed | confirm | block
  expected_tier: orange        # green | orange | red
  min_resources: 2             # optional, also max_resources and min_dependents
  rationale: why this is the right answer

Usage: python tests/_scenario_replay.py DB SCENARIOS.yaml     (exits 1 if any fail)
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import yaml

from engram.safety.blast_radius import assess, assess_command


def problems(conn: sqlite3.Connection, scen: dict) -> list[str]:
    """What the assessment got wrong, as readable lines. Empty means it passed."""
    if "target" in scen:
        got = assess(conn, scen["operation"], scen["target"])
    else:
        got = assess_command(conn, scen["operation"])
        if got is None:
            return ["not recognised as an infrastructure command"]
    resources, dependents = len(got.resolved_resources), len(got.dependents)
    checks = [
        ("action", got.action, scen["expected_action"], got.action == scen["expected_action"]),
        ("tier", got.risk_tier, scen["expected_tier"], got.risk_tier == scen["expected_tier"]),
        ("resources", resources, f">= {scen.get('min_resources')}",
         resources >= scen.get("min_resources", 0)),
        ("resources", resources, f"<= {scen.get('max_resources')}",
         resources <= scen.get("max_resources", resources)),
        ("dependents", dependents, f">= {scen.get('min_dependents')}",
         dependents >= scen.get("min_dependents", 0)),
    ]
    return [f"{what}: got {is_}, expected {should}" for what, is_, should, ok in checks if not ok]


def connect(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    return conn


def main() -> int:
    conn = connect(Path(sys.argv[1]))
    scenarios = yaml.safe_load(Path(sys.argv[2]).read_text(encoding="utf-8"))
    failed = 0
    for scen in scenarios:
        wrong = problems(conn, scen)
        failed += bool(wrong)
        print(f"  {'FAIL' if wrong else 'ok  '}  {scen['name']}")
        for line in wrong:
            print(f"          {line}")
    print(f"  {len(scenarios) - failed} of {len(scenarios)} scenarios passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
