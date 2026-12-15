#!/bin/zsh
set -euo pipefail
cd "${0:A:h}/.."
audio_test_dir=$(mktemp -d "${TMPDIR:-/tmp}/audio-overflow-tests.XXXXXX")
trap 'rm -rf "$audio_test_dir"' EXIT
python3 - "$audio_test_dir/AudioOverflowPolicy.swift" <<'PYEXTRACT'
import sys
from pathlib import Path
source = Path('GenshinStream/Media/StreamAudio.swift').read_text()
start = source.index('enum AudioOverflowPolicy {')
end = source.index('\n}\n', start) + 3
Path(sys.argv[1]).write_text(source[start:end])
PYEXTRACT
/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc \
    -sdk /Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk -target arm64-apple-macos14.0 \
    "$audio_test_dir/AudioOverflowPolicy.swift" Tests/AudioOverflowTests.swift -o "$audio_test_dir/audio-overflow-tests"
"$audio_test_dir/audio-overflow-tests"
