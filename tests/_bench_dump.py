"""Index one repo into a fresh database and print what was found.

Usage: python tests/_bench_dump.py REPO OUT_DIR
Leaves OUT_DIR/engram.db and OUT_DIR/bench.json, which _bench_summary.py reads.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

_COUNTED = ("project", "file", "resource", "entity", "edge", "technology")


def index(repo: Path, out: Path) -> float:
    """Seconds taken by `engram index`, interpreter start included."""
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("engram.db*"):
        old.unlink()
    started = time.perf_counter()
    subprocess.run([sys.executable, "-m", "engram.cli", "index", "--path", str(repo)], check=True,
                   env={**os.environ, "ENGRAM_DATA_DIR": str(out)}, stdout=subprocess.DEVNULL)
    return time.perf_counter() - started


def measure(db: Path) -> dict:
    conn = sqlite3.connect(db)

    def groups(sql: str) -> list[list]:
        return [list(r) for r in conn.execute(sql)]

    return {
        "counts": {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in _COUNTED},
        "resource_kinds": groups(
            "SELECT kind, count(*) FROM resource GROUP BY kind ORDER BY 2 DESC, 1"),
        "edge_types": groups(
            "SELECT rel_type, count(*) FROM edge GROUP BY rel_type ORDER BY 2 DESC, 1"),
        "environments": groups(
            "SELECT coalesce(nullif(environment, ''), 'unknown'), count(*) FROM resource "
            "GROUP BY 1 ORDER BY 2 DESC, 1"),
        "in_several_formats": groups(
            "SELECT name, count(DISTINCT kind), group_concat(DISTINCT kind) FROM resource "
            "WHERE name <> '' GROUP BY name HAVING count(DISTINCT kind) >= 2 ORDER BY 2 DESC, 1"),
    }


def main() -> None:
    repo, out = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
    seconds = index(repo, out)
    found = {"repo": repo.name, "seconds": round(seconds, 2), **measure(out / "engram.db")}
    (out / "bench.json").write_text(json.dumps(found, indent=2), encoding="utf-8")

    print(f"  indexed in {seconds:.2f}s:", ", ".join(f"{n} {t}" for t, n in found["counts"].items()))
    for title, key in (("kinds", "resource_kinds"), ("edges", "edge_types"),
                       ("environments", "environments"),
                       ("in several formats", "in_several_formats")):
        rows = found[key]
        more = f", and {len(rows) - 8} more" if len(rows) > 8 else ""
        print(f"  {title}:", ", ".join(f"{r[0]} {r[1]}" for r in rows[:8]) + more)


if __name__ == "__main__":
    main()
