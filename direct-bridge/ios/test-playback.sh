#!/bin/zsh
set -euo pipefail
cd "${0:A:h}"
mkdir -p build
/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc \
    -sdk /Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk -target arm64-apple-macos14.0 \
    GenshinStream/Media/PlaybackTimeline.swift Tests/PlaybackTimelineTests.swift -o build/playback-tests
build/playback-tests
