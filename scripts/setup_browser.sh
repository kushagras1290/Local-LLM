#!/bin/sh
# Install the browser that the browser tools drive: Playwright's pinned Chromium headless shell,
# and nothing else. It goes under .tools/playwright (or $SUAR_BROWSERS), never into ~/Library.
# Safe to run again: an installed build is left as it is.
set -eu
root="$(cd "$(dirname "$0")/.." && pwd)"
python="$root/.venv/bin/python"
target="${SUAR_BROWSERS:-$root/.tools/playwright}"
[ -x "$python" ] || { echo "no virtualenv at $root/.venv" >&2; exit 2; }
"$python" -c "import playwright" 2>/dev/null || {
  echo "playwright is not installed; install the 'browser' extra first" >&2
  exit 2
}
mkdir -p "$target"
PLAYWRIGHT_BROWSERS_PATH="$target" "$python" -m playwright install --only-shell --no-progress chromium
echo "$target"
