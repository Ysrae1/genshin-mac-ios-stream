#!/bin/zsh
set -euo pipefail
cd "${0:A:h}"
umask 077
mkdir -p runtime transports/peer/build
xcrun clang -fobjc-arc -fblocks -Wall -Wextra -Werror -framework Foundation -framework IOKit transports/usb/coredevice/AssertionOwner.m -o transports/usb/coredevice/AssertionOwner
./video/capture/build.sh "$PWD/video/capture/build-native"
xcrun swiftc -swift-version 5 -O -parse-as-library transports/peer/Sources/{PeerHostMain,PeerProtocol,PeerTransport}.swift -o transports/peer/build/peer-host
cat >runtime/capture-with-metrics.command <<'WRAPPER'
#!/bin/zsh
set -euo pipefail
umask 077
d="${0:A:h}"
exec "$d/../video/capture/build-native/GameStreamCapture.app/Contents/MacOS/GameStreamCapture" "$@" --packet-trace --metrics-file "$d/capture-metrics-$$.json" 2>"$d/capture-metrics-$$.log"
WRAPPER
chmod 700 runtime/capture-with-metrics.command
./macos/build.sh
