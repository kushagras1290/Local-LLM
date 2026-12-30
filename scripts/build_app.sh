#!/bin/bash
# Build the menu bar app with the Command Line Tools. No Xcode and no developer account needed.
# The result is signed ad hoc, so it runs on this Mac only.
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
app="$root/dist/SUAR.app"
staging="$(mktemp -d "$root/dist-build.XXXXXX")"
trap 'rm -rf "$staging"' EXIT
bundle="$staging/SUAR.app"
mkdir -p "$bundle/Contents/MacOS"

cat > "$bundle/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>com.suar.mac</string>
<key>CFBundleName</key><string>SUAR</string>
<key>CFBundleExecutable</key><string>SUAR</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleShortVersionString</key><string>0.2.0</string>
<key>CFBundleVersion</key><string>1</string>
<key>LSMinimumSystemVersion</key><string>26.0</string>
<key>CFBundleIconFile</key><string>AppIcon</string>
</dict></plist>
PLIST
/usr/bin/plutil -insert SUARProject -string "$root" "$bundle/Contents/Info.plist"

/usr/bin/xcrun swiftc -O -swift-version 6 -target arm64-apple-macosx26.0 -parse-as-library \
  -warnings-as-errors -o "$bundle/Contents/MacOS/SUAR" "$root"/apps/macos/Sources/*.swift
mkdir -p "$bundle/Contents/Resources"
/usr/bin/xcrun swift "$root/apps/macos/icon.swift" "$staging/AppIcon.iconset"
/usr/bin/iconutil -c icns -o "$bundle/Contents/Resources/AppIcon.icns" "$staging/AppIcon.iconset"
/usr/bin/codesign --force --sign - --options runtime "$bundle"
/usr/bin/codesign --verify --strict "$bundle"
mkdir -p "$root/dist"
rm -rf "$app"
mv "$bundle" "$app"
echo "built $app"
# --install also puts a copy where Spotlight and the Applications folder show it.
if [[ "${1:-}" == "--install" ]]; then
  rm -rf /Applications/SUAR.app
  /usr/bin/ditto "$app" /Applications/SUAR.app
  echo "installed /Applications/SUAR.app"
  # One copy only, so Spotlight does not list SUAR twice.
  rm -rf "$app"
fi
