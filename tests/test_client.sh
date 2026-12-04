#!/usr/bin/env bash
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
CLIENT="$ROOT/scripts/client.sh"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

fail() { echo "FAIL: $*" >&2; exit 1; }
[ -x "$CLIENT" ] || fail "client.sh is executable"
help=$($CLIENT --help)
grep -q 'check\|run\|resume\|history' <<<"$help" || fail "CLI commands are documented"
if $CLIENT run upload --file /no/such/file --minutes 1 --state "$TMP/state" --output "$TMP/out" >/dev/null 2>&1; then
  fail "missing credentials must block"
fi
if [ -e "$TMP/state" ] || [ -e "$TMP/out" ]; then
  fail "blocked preflight must not create artifacts"
fi
echo 'shell client tests: OK'
