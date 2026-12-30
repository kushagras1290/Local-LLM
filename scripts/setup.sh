#!/bin/bash
# Set up SUAR on a new Mac: environment, pinned model, helpers and the app.
# Safe to rerun. Everything it downloads stays inside this folder.
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"

fail() {
  echo "error: $1" >&2
  exit 1
}

[[ "$(uname -m)" == "arm64" ]] || fail "SUAR needs an Apple Silicon Mac"
[[ "$(sw_vers -productVersion | cut -d. -f1)" -ge 26 ]] || fail "SUAR needs macOS 26 or newer"
xcrun --find swiftc >/dev/null 2>&1 || fail "install the Command Line Tools: xcode-select --install"
command -v uv >/dev/null 2>&1 || fail "install uv first: https://docs.astral.sh/uv/ (brew install uv)"

export UV_PYTHON_INSTALL_DIR="$root/.tools/python"
uv sync --extra inference --extra browser
scripts/fetch_model.sh
scripts/setup_browser.sh
for helper in desktop memory voice media; do
  scripts/build_helper.sh "$helper"
done
scripts/build_app.sh --install

echo
echo "Done. Start it with:  $root/.venv/bin/suar service start"
echo "Then open SUAR from Applications."
