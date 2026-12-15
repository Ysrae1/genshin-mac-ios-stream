#!/bin/bash
set -euo pipefail
BASE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
mkdir -p "$BASE/build"
xcrun swiftc -O -framework AppKit -framework ApplicationServices \
  "$BASE/GameHelperAX.swift" -o "$BASE/build/GameHelperAX"
# The main host build embeds and signs this executable with its own identity.
