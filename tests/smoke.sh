#!/usr/bin/env bash
# The installed commands, end to end, in a throwaway home: bash tests/smoke.sh
# Needs `engram` and `engram-hook` on PATH. Touches nothing outside its temp folder.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
export HOME="$WORK/home" ENGRAM_DATA_DIR="$WORK/data"
mkdir -p "$HOME"
REPO="$WORK/repo"

fail() { echo "FAIL: $*" >&2; exit 1; }

# expect CODE TEXT COMMAND...  runs COMMAND, checks its exit code and that it printed TEXT
expect() {
    local want="$1" text="$2" got=0 out
    shift 2
    out="$("$@" 2>&1)" || got=$?
    [ "$got" = "$want" ] || fail "'$*' exited $got, expected $want: $out"
    case "$out" in *"$text"*) ;; *) fail "'$*' did not print '$text': $out" ;; esac
    echo "ok    $*"
}

# hook CODE TEXT COMMAND  sends COMMAND to the hook the way Claude Code does
hook() {
    printf '{"tool_name":"Bash","cwd":"%s","tool_input":{"command":"%s"}}' "$REPO" "$3" \
        > "$WORK/event.json"
    expect "$1" "$2" sh -c 'engram-hook < "$1"' hook "$WORK/event.json"
}

bash "$HERE/build_fixture.sh" "$REPO"
expect 0 ""           engram init
expect 0 ""           engram index --path "$REPO"

expect 4 "production" engram assess "terraform destroy" datatalks_prod_db
expect 3 "CONFIRM"    engram assess "kubectl delete deployment nobody-knows-this"
expect 0 "PROCEED"    engram assess "kubectl get pods"

hook 2 "PRODUCTION"                    "cd infra/prod && terraform destroy -auto-approve"
hook 0 '"permissionDecision": "ask"'   "kubectl delete deployment nobody-knows-this"
hook 0 ""                              "kubectl get pods"

expect 0 "" engram emit-agents-md --target "$REPO/AGENTS.md"
expect 0 "" engram check-drift --target "$REPO/AGENTS.md"

MANIFEST="$REPO/infra/prod/k8s/payments-deployment.yaml"
cp "$MANIFEST" "$WORK/before.yaml"
expect 0 "" engram label --apply
grep -q "engram.io/risk-tier" "$MANIFEST" || fail "label did not write the manifest"
expect 0 "" engram unlabel --apply
cmp -s "$MANIFEST" "$WORK/before.yaml" || fail "unlabel did not restore the manifest byte for byte"

echo "All smoke checks passed."
