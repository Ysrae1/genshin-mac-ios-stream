# Mac 主机

以下命令都从仓库的 `direct-bridge` 目录运行。Mac App 构建时会记录源码目录和 Python 解释器路径。移动仓库或更换 Python 后请重新构建。

## 构建

```sh
export GENSHIN_HOST_PYTHON="$(command -v python3)"
./build-mac.sh
```

建议使用 Python 3.11 或更新版本。原生观看路径使用 Python 标准库。构建脚本编译采集器、附近连接和 USB 辅助程序、主机 App，并在本机签名。构建不会启动游戏或申请录屏权限。主要产物如下。

- `macos/UI/build/原神串流主机.app`
- `video/capture/build-native/GameStreamCapture.app`

只想使用局域网观看时，可以单独构建采集器。

```sh
./video/capture/build.sh "$PWD/video/capture/build-native"
```

## 局域网观看

1. 在 Mac 本机打开目标窗口，确保它可见。检查采集权限，缺少权限时再执行申请命令。

```sh
CAPTURE="$PWD/video/capture/build-native/GameStreamCapture.app/Contents/MacOS/GameStreamCapture"
"$CAPTURE" --preflight
# 如未授权，执行下一行并在系统设置中确认
"$CAPTURE" --request-permission
"$CAPTURE" --list-windows
```

2. 在列表里找到目标窗口的 `window_id`，不要分享包含私人窗口标题的完整列表。将下面两个变量替换成 Mac 实际使用的局域网 IPv4 和目标窗口编号。窗口重建后可能需要重新获取编号。

```sh
HOST='替换为 Mac 的局域网 IPv4'
WINDOW='替换为窗口编号'
python3 phone/server.py --view-only --host "$HOST" --video-window-id "$WINDOW" \
  --video-width 1920 --video-fps 60 --video-bitrate 40000000 --seconds 600
```

3. 在交互式终端中复制完整的临时链接，包含末尾的 `#token=…`。按 [iPhone 连接步骤](ios.md#连接与使用) 操作。窗口画面和声音使用原生传输。手机触摸不会转发给游戏，游戏仍在 Mac 操作。
4. 示例运行 600 秒，按 Control-C 提前结束。重启服务会更换令牌。此入口不需要同时开启主机 App，也不要同时启动第二个中继。

当前采集选项为 30 或 60 FPS，最大目标宽度 3840，码率单位是 bit/s。示例为 40 Mbps。画面间歇卡顿时可以先降低码率，保持窗口和其他选项不变做对照。

## 主机 App 与外部依赖

主机 App 包含设备配对、启动状态、窗口检查和会话管理。它的完整启动流程针对特定 CrossOver 环境，不能直接套用到任意游戏或任意容器。

- [engine.py](../direct-bridge/macos/startup/engine.py) 与 [arm_identity.py](../direct-bridge/macos/startup/arm_identity.py) 定义了 CrossOver 应用名、容器和游戏位置。示例为国服 YuanShen.exe。使用前核对环境，避免改错容器。
- ARM 冷启动流程尝试检查并开启游戏的 HDR 注册表开关。桌面 HDR 脚本也会修改该开关。普通窗口观看无需执行这些脚本。正在运行的游戏不会因此重新初始化 HDR。
- [启动预检](../direct-bridge/macos/startup/launch.py) 还会核对独立 Windows 启动器、游戏内 TouchBridge 接收组件、焦点监视程序和窗口测量工具。仓库保留 Mac 侧接口与校验，未分发 Windows 加载器、游戏内 DLL 或焦点监视程序。缺少依赖时，完整启动会在预检处停止。不要跳过身份及窗口校验。
- [窗口测量探针](../direct-bridge/launcher/window-geometry) 只读。单独构建时把 `TOUCH_BRIDGE_CXX` 设为 LLVM-MinGW 的 x86_64-w64-mingw32-clang++ 绝对路径，同目录需有 llvm-readobj，再执行 `python3 launcher/window-geometry/build.py`。
- USB 代码依赖系统设备信任及本机的设备服务环境。附近连接、USB 和配对启动都没有在全新设备上完成端到端安装验证。

## 隐私

临时链接、设备记录和会话文件仅供本机使用。设备配对的保护不等于 HTTP 媒体链路加密。不要把 `runtime/`、`phone/session.json`、`session/connection.private.json`、密钥或诊断日志加入版本控制。
