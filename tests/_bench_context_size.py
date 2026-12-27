"""Compare one infra_context answer with the files it is drawn from.

Usage: python tests/_bench_context_size.py DB NAME [NAME ...]
"Files" are the indexed files that define something with that name: what an agent
would open to learn the same. Sizes are bytes; no tokenizer is involved.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from _scenario_replay import connect  # noqa: E402

from engram.mcp_tools.context import build_infra_context  # noqa: E402
from engram.mcp_tools.respond import size  # noqa: E402

conn = connect(Path(sys.argv[1]))
print("| Name | Files | Their size | Answer |")
print("|---|---:|---:|---:|")
for name in sys.argv[2:]:
    files = [Path(r[0]) for r in conn.execute(
        "SELECT DISTINCT file_path FROM resource WHERE name = ?", (name,))]
    total = sum(f.stat().st_size for f in files if f.is_file())
    answer = size(build_infra_context(conn, name, token_budget=2000))
    print(f"| `{name}` | {len(files)} | {total:,} B | {answer:,} B |")
