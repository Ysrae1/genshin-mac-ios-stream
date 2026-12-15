#!/bin/zsh
set -eu
CAPTURE_DIR="${0:A:h}"
CAPTURE_BUILD_DIR="${1:-$CAPTURE_DIR/build}"
APP="$CAPTURE_BUILD_DIR/GameStreamCapture.app"
mkdir -p "$APP/Contents/MacOS"
xcrun swiftc -swift-version 5 -parse-as-library -O -target arm64-apple-macosx14.2 \
  -framework Foundation -framework ScreenCaptureKit -framework VideoToolbox \
  -framework CoreMedia -framework CoreVideo -framework CoreGraphics -framework AudioToolbox \
  "$CAPTURE_DIR/GameStreamCapture.swift" -o "$APP/Contents/MacOS/GameStreamCapture"
cp "$CAPTURE_DIR/Info.plist" "$APP/Contents/Info.plist"
codesign --force --sign - --identifier local.touchbridge.GameStreamCapture "$APP"
codesign --verify --strict "$APP"
print -r -- "$APP/Contents/MacOS/GameStreamCapture"
