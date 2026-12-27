"""Print the results of tests/benchmark_real_repos.sh as a markdown table.

Usage: python tests/_bench_summary.py OUT_DIR
"""

import json
import sys
from pathlib import Path

print("| Repo | Files | Resources | Entities | Edges | Named in 2+ formats | Index time |")
print("|---|---:|---:|---:|---:|---:|---:|")
for path in sorted(Path(sys.argv[1]).glob("*/bench.json")):
    d = json.loads(path.read_text(encoding="utf-8"))
    c = d["counts"]
    print(f"| {d['repo']} | {c['file']:,} | {c['resource']:,} | {c['entity']:,} | {c['edge']:,} "
          f"| {len(d['in_several_formats'])} | {d['seconds']:.1f} s |")
