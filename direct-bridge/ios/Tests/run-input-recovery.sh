#!/bin/zsh
set -euo pipefail
cd "${0:A:h}/.."
recovery_test_dir=$(mktemp -d "${TMPDIR:-/tmp}/input-recovery-tests.XXXXXX")
trap 'rm -rf "$recovery_test_dir"' EXIT
/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc -swift-version 5 \
    -sdk /Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk -target arm64-apple-macos14.4 \
    GenshinStream/Core/StreamProtocol.swift GenshinStream/Core/Connection.swift GenshinStream/Core/Geometry.swift GenshinStream/Network/SessionController.swift \
    GenshinStream/Input/MotionInput.swift GenshinStream/Input/MotionFrameBuffer.swift \
    Tests/InputRecoveryTests.swift -o "$recovery_test_dir/input-recovery-tests"
"$recovery_test_dir/input-recovery-tests"
