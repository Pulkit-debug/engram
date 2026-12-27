#!/usr/bin/env bash
# End-to-end check: every main command against a small generated repo.
#
#   bash tests/full_demo.sh [EMPTY_DIR]     # default: a new temporary directory
#
# Works on macOS, Linux and Git Bash. Your own Engram index and the config of your
# agents are not touched. Stops at the first check that fails.

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PROJECT="$(dirname "$HERE")"
SCRATCH="${1:-$(mktemp -d "${TMPDIR:-/tmp}/engram-demo.XXXXXX")}"
mkdir -p "$SCRATCH"
SCRATCH="$(cd "$SCRATCH" && pwd)"
if [ -n "$(ls -A "$SCRATCH")" ]; then
    echo "$SCRATCH is not empty." >&2
    exit 1
fi

if [ -n "${PYTHON:-}" ]; then PY="$PYTHON"
elif [ -x "$PROJECT/.venv/bin/python" ]; then PY="$PROJECT/.venv/bin/python"
elif [ -x "$PROJECT/.venv/Scripts/python.exe" ]; then PY="$PROJECT/.venv/Scripts/python.exe"
else PY="$(command -v python3 || command -v python)"; fi
"$PY" -c "import engram" 2>/dev/null || {
    echo "Engram is not importable by $PY. Run: pip install -e . (or set PYTHON)." >&2
    exit 1
}

FIXTURE="$SCRATCH/shop"
export ENGRAM_DATA_DIR="$SCRATCH/db" HOME="$SCRATCH/home" USERPROFILE="$SCRATCH/home"
mkdir -p "$HOME/.claude" "$HOME/.cursor"
cd "$SCRATCH"

CHECKS=0
step() { echo; echo "--- $*"; }
fail() { echo "FAILED: $*" >&2; exit 1; }
# run EXPECTED_EXIT_CODE args...    runs engram, shows and keeps the output in $OUT
run() {
    local want="$1" got=0; shift
    echo "\$ engram $*"
    OUT="$("$PY" -m engram.cli "$@" 2>&1)" || got=$?
    echo "$OUT" | sed 's/^/    /'
    [ "$got" = "$want" ] || fail "exit code $got, expected $want"
    CHECKS=$((CHECKS + 1))
}
has() { case "$OUT" in *"$1"*) ;; *) fail "the output does not mention: $1" ;; esac; }
# hook EXPECTED_EXIT_CODE command     sends it the way Claude Code does
hook() {
    local got=0
    echo "\$ $2    # through the hook"
    OUT="$(printf '{"tool_name":"Bash","tool_input":{"command":"%s"}}' "$2" \
        | "$PY" -m engram.cli hook 2>&1)" || got=$?
    [ -z "$OUT" ] || echo "$OUT" | sed 's/^/    /'
    [ "$got" = "$1" ] || fail "the hook exited $got, expected $1"
    CHECKS=$((CHECKS + 1))
}

step "Index a repo with Terraform, Kubernetes, Helm, Compose, Jenkins, Python and Node"
bash "$HERE/build_fixture.sh" "$FIXTURE" > /dev/null
run 0 index --path "$FIXTURE"

step "Destroying the production database is blocked, and its dependents are named"
run 4 assess "terraform destroy" datatalks_prod_db
has "aws_ecs_service payments"; has "aws_ecs_service orders"

step "A whole command line works too; the directory says what terraform would act on"
run 4 assess "cd shop/infra/prod && terraform destroy -auto-approve"
run 3 assess "terraform destroy" --cwd shop/infra/staging
run 0 assess "kubectl get pods -n prod"

step "The Claude Code hook: deny (exit 2), ask (JSON), or stay silent"
hook 2 "terraform destroy -target=aws_db_instance.datatalks_prod_db"; has "BLOCK"
hook 0 "terraform destroy -target=aws_db_instance.staging_db"; has '"permissionDecision": "ask"'
hook 0 "kubectl get pods"
[ -z "$OUT" ] || fail "the hook should say nothing about a read-only command"

step "AGENTS.md: write it, find it up to date, notice an edit"
run 0 emit-agents-md --target "$FIXTURE/AGENTS.md"
run 0 check-drift --target "$FIXTURE/AGENTS.md"
sed 's/datatalks_prod_db/nothing_important/' "$FIXTURE/AGENTS.md" > edited.md
cat edited.md > "$FIXTURE/AGENTS.md"
run 1 check-drift --diff --target "$FIXTURE/AGENTS.md"
run 2 emit-agents-md --target "$FIXTURE/AGENTS.md"
run 0 emit-agents-md --force --target "$FIXTURE/AGENTS.md"

step "Labels go into the source files and come out again without a trace"
cp -R "$FIXTURE/infra" before
run 0 label --apply --diff
has 'engram.io/risk-tier: "red"'
if diff -r before "$FIXTURE/infra" > /dev/null; then fail "label changed nothing"; fi
run 0 unlabel --apply
diff -r before "$FIXTURE/infra" || fail "unlabel did not restore the files"

step "Tell Engram what a resource is when the files do not say"
"$PY" - <<'PYEOF'
from engram.config import load_config
from engram.db import open_db
from engram.graph import (EntityRow, FileRow, ProjectRow, ResourceRow, entity_uid, resource_uid,
                          upsert_entity, upsert_file, upsert_project, upsert_resource)

# Stand-ins for `engram import-cloud aws`, which needs an AWS account.
conn = open_db(load_config())
upsert_project(conn, ProjectRow(path="", name="cloud"))
for name, env in (("made-by-hand", ""), ("payments-main", "production")):
    fp = f"aws://demo/us-east-1/rds/{name}"
    upsert_file(conn, FileRow(path=fp, project_path="", name=name,
                              modified_at="2026-05-16T00:00:00Z"))
    upsert_resource(conn, ResourceRow(
        uid=resource_uid("aws:rds:DBInstance", name, "us-east-1", fp), file_path=fp,
        kind="aws:rds:DBInstance", name=name, namespace="us-east-1", environment=env,
        properties={"endpoint": f"{name}.abc.us-east-1.rds.amazonaws.com",
                    "discovered_from": "aws-cli"}))
path = conn.execute("SELECT path FROM file WHERE name = 'main.py'").fetchone()[0]
upsert_entity(conn, EntityRow(
    uid=entity_uid("MAIN_DB", "env_var", path), file_path=path, name="MAIN_DB",
    entity_type="env_var", value="postgres://payments-main.abc.us-east-1.rds.amazonaws.com/p"))
conn.commit()
PYEOF
run 3 assess "aws rds delete-db-instance" made-by-hand
run 0 annotate aws:rds:DBInstance:made-by-hand --env production --owner platform-team
run 4 assess "aws rds delete-db-instance" made-by-hand
has "platform-team"

step "Link a file to the database its connection string points at"
run 0 infer
run 4 assess "aws rds delete-db-instance" payments-main
has "main.py"

step "Resources that exist in the cloud but in no Terraform, Helm or manifest file"
run 1 drift
has "made-by-hand"

step "What the MCP install would write (dry run)"
run 0 mcp install --target all --dry-run
has "claude-code"; has "cursor"

echo
echo "All $CHECKS checks passed. Files are in $SCRATCH"
