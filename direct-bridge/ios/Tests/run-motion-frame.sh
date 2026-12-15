#!/bin/zsh
set -euo pipefail
cd "${0:A:h:h}"
motion_frame_dir=$(mktemp -d "${TMPDIR:-/tmp}/genshin-motion-frame.XXXXXX")
trap 'rm -rf "$motion_frame_dir"' EXIT
/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc \
    -swift-version 5 -D MOTION_FRAME_TESTS \
    -sdk /Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk \
    -target arm64-apple-macos14.4 \
    GenshinStream/Core/StreamProtocol.swift GenshinStream/Core/Connection.swift GenshinStream/Core/Geometry.swift \
    GenshinStream/Input/MotionInput.swift GenshinStream/Input/MotionFrameBuffer.swift \
    GenshinStream/Network/SessionController.swift \
    Tests/InputRecoveryTests.swift Tests/MotionFrameTests.swift -o "$motion_frame_dir/motion-frame-tests"
"$motion_frame_dir/motion-frame-tests" "$@"
