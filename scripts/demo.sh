#!/usr/bin/env bash
# End-to-end demo of the merge queue against a running service.
#
#   docker compose up -d --build
#   ./scripts/demo.sh
#
# Set BASE to override the service URL (default http://localhost:8000).
# Set REPO_PATH to run git commands against a local repo instead of
# `docker compose exec merge-queue git -C /repo`.
set -euo pipefail

BASE="${BASE:-http://localhost:8000}"

if [[ -n "${REPO_PATH:-}" ]]; then
  git_repo() { git -C "$REPO_PATH" "$@"; }
else
  git_repo() { docker compose exec -T merge-queue git -C /repo "$@"; }
fi

json_get() { python3 -c "import json,sys; print(json.load(sys.stdin)$1)"; }

step() { printf '\n\033[1m== %s ==\033[0m\n' "$*"; }

step "service info"
curl -s "$BASE/" | python3 -m json.tool

step "developer branches in the repo"
git_repo for-each-ref --format='%(refname:short) %(objectname:short)' refs/heads/

MAIN_BEFORE=$(git_repo rev-parse main)
SHA_MUL=$(git_repo rev-parse feature/multiply)
SHA_GREET=$(git_repo rev-parse feature/greet)

step "submit feature/multiply ($SHA_MUL)"
ITEM1=$(curl -s -X POST "$BASE/queue" -H 'content-type: application/json' -d "{\"sha\": \"$SHA_MUL\"}")
echo "$ITEM1" | python3 -m json.tool
ID1=$(echo "$ITEM1" | json_get "['id']")
CAND1=$(echo "$ITEM1" | json_get "['candidate']")

step "submit feature/greet ($SHA_GREET)"
ITEM2=$(curl -s -X POST "$BASE/queue" -H 'content-type: application/json' -d "{\"sha\": \"$SHA_GREET\"}")
echo "$ITEM2" | python3 -m json.tool
ID2=$(echo "$ITEM2" | json_get "['id']")
CAND2=$(echo "$ITEM2" | json_get "['candidate']")

step "CI polls pending jobs (both are testable right now)"
curl -s "$BASE/ci/jobs" | python3 -m json.tool

step "CI reports success for the LATER item first -> nothing merges yet"
curl -s -X POST "$BASE/ci/report" -H 'content-type: application/json' \
  -d "{\"item_id\": $ID2, \"candidate\": \"$CAND2\", \"success\": true}" | python3 -m json.tool

step "CI reports success for the head -> both promote (baseline unchanged)"
curl -s -X POST "$BASE/ci/report" -H 'content-type: application/json' \
  -d "{\"item_id\": $ID1, \"candidate\": \"$CAND1\", \"success\": true}" | python3 -m json.tool

step "main after promotion"
git_repo log --oneline --graph main | head -6 || true

step "release audit: what did the queue advance between the two releases?"
MAIN_AFTER=$(git_repo rev-parse main)
curl -s -X POST "$BASE/releases/commits" -H 'content-type: application/json' \
  -d "{\"old_sha\": \"$MAIN_BEFORE\", \"new_sha\": \"$MAIN_AFTER\"}" | python3 -m json.tool

step "promotion credentials stored in the repository (survive restarts)"
git_repo for-each-ref --format='%(refname) -> %(objectname:short)' refs/merge-queue-promoted/

step "final queue state"
curl -s "$BASE/queue" | python3 -m json.tool
