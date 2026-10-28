#!/usr/bin/env bash
# Runs the test suite of every service and prints one summary line per service.
# Usage (from anywhere):  scripts/test-all.sh            Extra arguments go to pytest: scripts/test-all.sh -k enroll
set -u
root="$(cd "$(dirname "$0")/.." && pwd)"
failed=0
summary=""
for service in runner tools-server openwebui tool-sync mcp-actions; do
    printf '\n=== %s ===\n' "$service"
    (cd "$root/$service" && uv run pytest -q "$@")
    code=$?
    if [ "$code" -eq 0 ]; then summary+="$service: OK"$'\n'; else summary+="$service: FAILED ($code)"$'\n'; failed=1; fi
done
# The Claude Code workspace has no package: its hook tests run with a throwaway pytest.
printf '\n=== claude ===\n'
(cd "$root/claude" && uv run --no-project --with pytest pytest -q tests "$@")
if [ $? -eq 0 ]; then summary+="claude: OK"$'\n'; else summary+="claude: FAILED"$'\n'; failed=1; fi
printf '\n=== Summary ===\n%s' "$summary"
exit "$failed"
