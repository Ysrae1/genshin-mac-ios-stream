#!/bin/zsh
set -euo pipefail
cd "${0:A:h}/.."
mkdir -p build/device-trust-tests
xcrun swiftc -sdk /Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk \
  -target arm64-apple-macos14.0 GenshinStream/Trust/DeviceTrust.swift Tests/DeviceTrustTests.swift \
  -o build/device-trust-tests/checks
build/device-trust-tests/checks build/device-trust-tests/swift-wire-vector.json
