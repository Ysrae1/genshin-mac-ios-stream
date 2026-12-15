#!/bin/zsh
set -euo pipefail
cd "${0:A:h}"
workspace="$(cd ../.. && pwd)"
output="${GENSHIN_HOST_BUILD_DIR:-$PWD/UI/build}"
app="$output/原神串流主机.app"
python_path="${GENSHIN_HOST_PYTHON:-/opt/homebrew/bin/python3}"
reference_app="${GENSHIN_HOST_REQUIREMENT_REFERENCE:-}"
if [[ -n "$reference_app" && "${reference_app:A}" == "${app:A}" ]]; then
  print -u2 '参考 App 必须与本次构建输出分开存放。'
  exit 2
fi
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources" "$output/HostIcon.iconset"
cat > "$app/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>local.genshin.streamhost</string>
<key>CFBundleName</key><string>原神串流主机</string>
<key>CFBundleDisplayName</key><string>原神串流主机</string>
<key>CFBundleExecutable</key><string>GenshinStreamHost</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleShortVersionString</key><string>0.1.0</string>
<key>CFBundleVersion</key><string>1</string>
<key>CFBundleIconFile</key><string>HostIcon</string>
<key>LSMinimumSystemVersion</key><string>14.0</string>
<key>NSHighResolutionCapable</key><true/>
<key>NSLocalNetworkUsageDescription</key><string>用于连接局域网内的 iPhone，并检查原神串流服务的连接状态。</string>
<key>NSBonjourServices</key><array><string>_genshin-start._tcp</string></array>
<key>NSPrincipalClass</key><string>NSApplication</string>
<key>NSHumanReadableCopyright</key><string>本地原神串流工具</string>
</dict></plist>
PLIST
"$python_path" - "$workspace" "$python_path" "$app/Contents/Resources/HostConfiguration.plist" <<'PY'
import plistlib, sys
with open(sys.argv[3], "wb") as output:
    plistlib.dump({"Workspace": sys.argv[1], "Python": sys.argv[2]}, output)
PY
icon_source="$workspace/direct-bridge/ios/GenshinStream/Assets.xcassets/AppIcon.appiconset"
for size in 16 32 128 256 512; do
  cp "$icon_source/AppIcon-${size}.png" "$output/HostIcon.iconset/icon_${size}x${size}.png"
  doubled=$((size * 2))
  cp "$icon_source/AppIcon-${doubled}.png" "$output/HostIcon.iconset/icon_${size}x${size}@2x.png"
done
xcrun iconutil -c icns "$output/HostIcon.iconset" -o "$app/Contents/Resources/HostIcon.icns"
xcrun swiftc -swift-version 5 -O -target arm64-apple-macosx14.0 \
  -framework AppKit -framework ApplicationServices startup/GameHelperAX.swift \
  -o "$app/Contents/MacOS/GameHelperAX"
xcrun swiftc -swift-version 5 -O -target arm64-apple-macosx14.0 \
  -framework AppKit -framework SwiftUI -framework CoreImage \
  UI/HostModel.swift UI/HostView.swift UI/StartupModel.swift UI/TrustInvitation.swift UI/HostAppearance.swift UI/main.swift \
  -o "$app/Contents/MacOS/GenshinStreamHost"
"$python_path" - "$app" <<'PY'
import hashlib, os, re, subprocess, sys

app = sys.argv[1]
requested = os.environ.get("GENSHIN_HOST_SIGN_IDENTITY", "-")
reference = os.environ.get("GENSHIN_HOST_REQUIREMENT_REFERENCE")

def run(arguments, label):
    try:
        result = subprocess.run(arguments, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        raise SystemExit(label + "失败或超时；未修改系统权限。") from None
    if result.returncode:
        # codesign/security diagnostics can contain certificate names and team IDs.
        raise SystemExit(label + "失败；已隐藏可能包含签名身份的诊断。")
    return result.stdout + result.stderr

def requirement(path):
    raw = run(["/usr/bin/codesign", "--display", "--requirements", "-", path], "读取指定要求")
    match = re.search(r"^(?:#\s*)?designated => (.+)$", raw, re.M)
    if not match:
        raise SystemExit("签名没有可验证的指定要求。")
    return match.group(1)

identity = "-"
if requested != "-":
    raw = run(["/usr/bin/security", "find-identity", "-v", "-p", "codesigning"], "查找已有签名身份")
    identities = re.findall(r'^\s*\d+\)\s+([0-9A-Fa-f]{40})\s+"(Apple Development:[^"\n]+)"\s*$', raw, re.M)
    matches = [(digest, name) for digest, name in identities
               if requested.upper() == digest.upper() or requested == name or requested == "Apple Development"]
    if len(matches) != 1:
        raise SystemExit("需要唯一有效的 Apple Development 身份；请通过 GENSHIN_HOST_SIGN_IDENTITY 指定现有证书的 SHA-1 摘要。")
    identity = matches[0][0]

reference_requirement = requirement(reference) if reference else None
run(["/usr/bin/codesign", "--force", "--sign", identity, app + "/Contents/MacOS/GameHelperAX"], "助手组件签名")
run(["/usr/bin/codesign", "--force", "--sign", identity, app], "代码签名")
run(["/usr/bin/codesign", "--verify", "--strict", app], "严格签名校验")
current_requirement = requirement(app)
run(["/usr/bin/codesign", "--verify", "--strict", "-R", "=" + current_requirement, app], "指定要求校验")
code_hash_bound = bool(re.search(r"\bcdhash\b", current_requirement))
if identity != "-" and (code_hash_bound or "anchor apple" not in current_requirement):
    raise SystemExit("Apple Development 产物未得到预期的证书身份要求，停止交付。")
if reference_requirement:
    run(["/usr/bin/codesign", "--verify", "--strict", "-R", "=" + reference_requirement, app], "新版本匹配参考指定要求")
    run(["/usr/bin/codesign", "--verify", "--strict", "-R", "=" + current_requirement, reference], "参考版本匹配新指定要求")
    print("参考版本与本次产物的指定要求互相兼容。")
mode = "ad-hoc（指定要求绑定代码版本）" if identity == "-" else "Apple Development（证书身份）"
print("签名及指定要求校验通过：" + mode)
print("指定要求 SHA-256：" + hashlib.sha256(current_requirement.encode()).hexdigest())
PY
print "$app"
