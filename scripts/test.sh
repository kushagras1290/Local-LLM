#!/bin/sh
# Every suite at once: unit, plus the security and integration files split into groups.
# Usage: scripts/test.sh [GROUPS]   (groups per split suite, default 4)
set -u
cd "$(dirname "$0")/.." || exit 2
groups="${1:-4}"
logs=$(mktemp -d "${TMPDIR:-/tmp}/suar-test.XXXXXX") || exit 2
export PYTHONPATH=tests

run() {
  name="$1"
  shift
  .venv/bin/pytest -p no:cacheprovider "$@" >"$logs/$name.log" 2>&1
  echo $? >"$logs/$name.status"
}

run unit tests/unit &
for suite in security integration; do
  group=0
  while [ "$group" -lt "$groups" ]; do
    # Largest files first, dealt out in turn, so that no group gets all the slow ones.
    files=$(ls -S tests/$suite/test_*.py | awk -v n="$groups" -v g="$group" 'NR % n == g')
    # shellcheck disable=SC2086 # one argument per file; the names contain no spaces
    run "$suite-$group" $files &
    group=$((group + 1))
  done
done
wait

failed=0
for status in "$logs"/*.status; do
  log="${status%.status}.log"
  printf '%-16s %s\n' "$(basename "$log" .log)" "$(tail -1 "$log")"
  if [ "$(cat "$status")" != 0 ]; then
    failed=1
    grep -E '^(FAILED|ERROR)' "$log"
  fi
done
echo "logs: $logs"
exit "$failed"
