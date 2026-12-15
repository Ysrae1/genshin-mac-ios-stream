#!/bin/zsh
set -euo pipefail
cd "${0:A:h}"
mkdir -p build
/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc \
    -sdk /Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk -target arm64-apple-macos14.0 \
    GenshinStream/Core/StreamProtocol.swift GenshinStream/Core/Geometry.swift \
    GenshinStream/Core/Connection.swift Tests/CoreTests.swift -o build/core-tests
build/core-tests
