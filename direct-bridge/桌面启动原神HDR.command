#!/bin/zsh
set -eu
exec /opt/homebrew/bin/python3 -B "${0:A:h}/macos/startup/desktop_hdr.py"
