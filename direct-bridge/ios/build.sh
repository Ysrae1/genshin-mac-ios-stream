#!/bin/zsh
set -euo pipefail
cd "${0:A:h}"
case "${1:-device}" in
  device) sdk=iphoneos; destination='generic/platform=iOS'; output=${BUILD_ROOT:-build}/DerivedData ;;
  simulator) sdk=iphonesimulator; destination='generic/platform=iOS Simulator'; output=${BUILD_ROOT:-build}/SimulatorData ;;
  *) print -u2 'Usage: ./build.sh [device|simulator]'; exit 2 ;;
esac
/Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild \
  -quiet -project GenshinStream.xcodeproj -scheme GenshinStream -configuration Release \
  -sdk "$sdk" -destination "$destination" -derivedDataPath "$output" \
  CODE_SIGNING_ALLOWED=NO build
