#!/usr/bin/env bash
# Index six public DevOps repos and replay the scenarios in tests/scenarios/.
#
#   bash tests/benchmark_real_repos.sh [REPOS_DIR] [OUT_DIR]
#
# REPOS_DIR  where the clones are; missing ones are cloned (default: $TMPDIR/engram-bench/repos)
# OUT_DIR    one database per repo   (default: $ENGRAM_BENCH_OUT or $TMPDIR/engram-bench/out)
#
# The clones are only read. They follow each project's default branch, so counts drift
# over time; the commit that was measured is printed. Exits 1 if a scenario fails.
# Replay against the same databases later with:
#   ENGRAM_BENCH_OUT=<OUT_DIR> pytest tests/test_scenario_replay.py

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PROJECT="$(dirname "$HERE")"
WORK="${TMPDIR:-/tmp}/engram-bench"
REPOS_DIR="${1:-$WORK/repos}"
OUT="${2:-${ENGRAM_BENCH_OUT:-$WORK/out}}"
PY="${PYTHON:-$PROJECT/.venv/bin/python}"

REPOS="
vault-helm          https://github.com/hashicorp/vault-helm.git
cert-manager        https://github.com/cert-manager/cert-manager.git
terraform-aws-eks   https://github.com/terraform-aws-modules/terraform-aws-eks.git
microservices-demo  https://github.com/GoogleCloudPlatform/microservices-demo.git
awesome-compose     https://github.com/docker/awesome-compose.git
helm-charts         https://github.com/prometheus-community/helm-charts.git
"

"$PY" -c "import engram" 2>/dev/null || {
    echo "Engram is not importable by $PY. Run: pip install -e '.[dev]' (or set PYTHON)." >&2
    exit 1
}

mkdir -p "$REPOS_DIR" "$OUT"
failed=0
while read -r name url; do
    [ -n "$name" ] || continue
    repo="$REPOS_DIR/$name"
    [ -d "$repo" ] || git clone --quiet --depth 1 "$url" "$repo"
    echo
    echo "=== $name  $(git -C "$repo" log -1 --format='%h %cs' 2>/dev/null || true)"
    "$PY" "$HERE/_bench_dump.py" "$repo" "$OUT/$name"
    "$PY" "$HERE/_scenario_replay.py" "$OUT/$name/engram.db" "$HERE/scenarios/$name.yaml" \
        || failed=1
done <<< "$REPOS"

echo
echo "Databases: $OUT"
exit "$failed"
