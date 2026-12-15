#!/bin/zsh
set -euo pipefail
cd "${0:A:h}/.."
archive_test_dir=$(mktemp -d "${TMPDIR:-/tmp}/connection-failure-archive.XXXXXX")
trap 'rm -rf "$archive_test_dir"' EXIT
swift_compiler=/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc
"$swift_compiler" -swift-version 5 \
    -sdk /Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk -target arm64-apple-macos14.0 \
    GenshinStream/Core/Connection.swift GenshinStream/Network/ClientDiagnostics.swift Tests/ConnectionFailureArchiveTests.swift \
    -o "$archive_test_dir/connection-failure-archive-tests"
"$archive_test_dir/connection-failure-archive-tests"
"$swift_compiler" -swift-version 5 \
    -sdk /Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk -target arm64-apple-macos14.0 \
    GenshinStream/Core/Connection.swift GenshinStream/Network/ClientDiagnostics.swift Tests/AVPathArchiveTests.swift \
    -o "$archive_test_dir/av-path-archive-tests"
"$archive_test_dir/av-path-archive-tests"
"$swift_compiler" -typecheck -swift-version 5 \
    -sdk /Applications/Xcode.app/Contents/Developer/Platforms/iPhoneOS.platform/Developer/SDKs/iPhoneOS.sdk -target arm64-apple-ios17.0 \
    GenshinStream/Core/Connection.swift GenshinStream/Network/ClientDiagnostics.swift
print 'Passed iOS 17 diagnostics source typecheck.'
