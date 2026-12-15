#!/bin/zsh
set -euo pipefail
cd "${0:A:h}/.."
network_test_dir=$(mktemp -d "${TMPDIR:-/tmp}/network-failure-tests.XXXXXX")
trap 'rm -rf "$network_test_dir"' EXIT
swift_compiler=/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc
"$swift_compiler" -swift-version 5 \
    -sdk /Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk -target arm64-apple-macos14.0 \
    GenshinStream/Core/Connection.swift GenshinStream/Core/StreamProtocol.swift \
    GenshinStream/Network/NativeStream.swift Tests/NetworkFailureTests.swift \
    -o "$network_test_dir/network-failure-tests"
"$network_test_dir/network-failure-tests"
"$swift_compiler" -typecheck -swift-version 5 \
    -sdk /Applications/Xcode.app/Contents/Developer/Platforms/iPhoneOS.platform/Developer/SDKs/iPhoneOS.sdk -target arm64-apple-ios17.0 \
    GenshinStream/Core/Connection.swift GenshinStream/Core/StreamProtocol.swift GenshinStream/Core/Geometry.swift \
    GenshinStream/Input/MotionInput.swift GenshinStream/Input/MotionFrameBuffer.swift \
    GenshinStream/Network/NativeStream.swift GenshinStream/Network/SessionController.swift Tests/NetworkFailureTests.swift
print 'Passed iOS 17 network source typecheck with test media/diagnostics doubles.'
