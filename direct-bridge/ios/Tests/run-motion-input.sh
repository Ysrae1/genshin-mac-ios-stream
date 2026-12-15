#!/bin/zsh
set -euo pipefail
cd "${0:A:h:h}"
motion_test_dir=$(mktemp -d "${TMPDIR:-/tmp}/genshin-motion-tests.XXXXXX")
trap 'rm -rf "$motion_test_dir"' EXIT
/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc \
    -swift-version 5 \
    -sdk /Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk \
    -target arm64-apple-macos14.0 \
    GenshinStream/Input/MotionInput.swift Tests/MotionInputTests.swift \
    -o "$motion_test_dir/motion-input-tests"
"$motion_test_dir/motion-input-tests"
