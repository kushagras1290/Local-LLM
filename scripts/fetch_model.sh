#!/bin/bash
# Download the pinned model revision and verify every file before it becomes usable.
# Safe to rerun: verified files are kept, partial downloads resume, bad files are never installed.
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
inventory="$root/src/suar/inference/model-inventory.json"
field() { /usr/bin/plutil -extract "$1" raw -o - "$inventory"; }

repo="$(field repo)"
revision="$(field revision)"
target="$root/.models/${repo##*/}/$revision"
partial="$root/.models/partial-$revision"

matches() { # path sha256
  [[ -f "$1" && "$(/usr/bin/shasum -a 256 "$1" | /usr/bin/cut -d' ' -f1)" == "$2" ]]
}

mkdir -p "$target" "$partial"
/usr/bin/python3 -I -c '
import json, sys
for name, entry in json.load(open(sys.argv[1]))["files"].items():
    print(name, entry["sha256"])
' "$inventory" | while read -r name sha; do
  if matches "$target/$name" "$sha"; then
    echo "ok       $name"
    continue
  fi
  echo "fetching $name"
  /usr/bin/curl --fail --location --proto '=https' --proto-redir '=https' --silent --show-error \
    --retry 3 --connect-timeout 20 --speed-limit 1024 --speed-time 60 --continue-at - \
    --output "$partial/$name" "https://huggingface.co/$repo/resolve/$revision/$name"
  if ! matches "$partial/$name" "$sha"; then
    rm -f "$partial/$name"
    echo "error: $name does not match its pinned digest; it was discarded" >&2
    exit 1
  fi
  mv "$partial/$name" "$target/$name"
done
rmdir "$partial"
echo "model ready: $target"
