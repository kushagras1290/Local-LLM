#!/bin/sh
# Build one native helper: apps/helpers/<name>/*.swift -> dist/helpers/suar-<name>.
# An Info.plist beside the sources is embedded (privacy usage strings need it); an
# entitlements.plist beside them is applied to the ad hoc signature.
set -eu
name="${1:?usage: build_helper.sh NAME}"
root="$(cd "$(dirname "$0")/.." && pwd)"
source="$root/apps/helpers/$name"
out="$root/dist/helpers"
[ -d "$source" ] || { echo "no sources in $source" >&2; exit 2; }
mkdir -p "$out"
set -- -O -swift-version 6 -warnings-as-errors -o "$out/suar-$name"
if [ -f "$source/Info.plist" ]; then
  set -- "$@" -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker "$source/Info.plist"
fi
/usr/bin/xcrun swiftc "$@" "$source"/*.swift
if [ -f "$source/entitlements.plist" ]; then
  /usr/bin/codesign --force --sign - --entitlements "$source/entitlements.plist" "$out/suar-$name"
else
  /usr/bin/codesign --force --sign - "$out/suar-$name"
fi
echo "$out/suar-$name"
