<p align="center"><img src="direct-bridge/ios/GenshinStream/Assets.xcassets/AppIcon.appiconset/AppIcon-128.png" width="88" alt=""></p>

# 原神串流 · Mac → iPhone

用 Apple 芯片 Mac 采集游戏窗口和声音，在 iPhone 上观看、调整 HDR 曝光、录制视频。这里提供 macOS 主机、iOS 客户端和两端的串流协议源码。

**第一次使用请先走[局域网观看](docs/mac.md#局域网观看)。** 这条路径面向已打开的窗口，不依赖 Windows 输入组件。Mac 主机 App 的原神一键启动和游戏内触控另需外部组件，单独克隆本仓库无法完成这两项功能。

## 能做什么

| 功能 | 实现与边界 |
| --- | --- |
| 画面与声音 | ScreenCaptureKit 采集指定窗口，VideoToolbox 硬件编码。可选 H.264、HEVC 和 HEVC Main 10 PQ。 |
| 串流设置 | iPhone 三点菜单可以切换编码、码率、画面铺满和统计横幅。新连接在主机提供相应能力后优先请求 HDR。 |
| 曝光补偿 | HDR 模式可在手机与 Mac 之间切换处理位置。支持 −2 至 +1 EV、锁定和复位。0 EV 跳过曝光计算。 |
| 录制 | 直接封装收到的压缩视频和游戏声音。使用手机曝光时，开始录制前会请求 Mac 承担补偿，结束后尝试恢复。 |
| 输入与配对 | 包含 iOS 多点触控、设备信任、Mac 中继、附近连接与 USB 通道代码。观看模式不会把触点发给游戏。 |

## 开始使用

构建需要 Apple 芯片 Mac、完整 Xcode、iOS SDK 和 Python 3。采集器部署目标为 macOS 14.2，客户端为 iOS 17。建议使用带 iOS 26 或更新 SDK 的 Xcode。

```sh
git clone https://github.com/Ysrae1/genshin-mac-ios-stream.git
cd genshin-mac-ios-stream/direct-bridge
./build-mac.sh
open ios/GenshinStream.xcodeproj
```

1. 按 [iOS 构建指南](docs/ios.md) 设置自己的签名团队和 Bundle Identifier，安装到 iPhone。
2. 在 Mac 上打开要观看的游戏，按 [Mac 指南](docs/mac.md) 查找窗口编号并启动观看服务。
3. 在手机选「地址连接」和「局域网」，粘贴本次会话链接，点「连接游戏」。临时会话链接无需配对。

**只在可信局域网使用。** 观看服务用 HTTP 传输，持有完整链接的人可能访问窗口和声音。不要使用端口转发，不要公开会话链接、二维码、录屏或包含令牌的终端截图。

## 画面如何到达手机

```mermaid
flowchart LR
  A[Mac 游戏窗口] --> B[ScreenCaptureKit]
  B --> C[可选 Mac 曝光]
  C --> D[VideoToolbox 编码]
  D --> E[iPhone 接收]
  E --> F[解码与可选 Metal 曝光]
  F --> G[HDR 显示]
  E --> H[原码流录制]
```

HDR 编码只能说明传输格式。游戏自身是否输出 HDR、亮部是否已经裁切、手机屏幕当前能显示多亮，需要分别确认。手机补偿作用于解码后的画面，无法恢复采集前已丢失的高光细节。

## 阅读源码

- [采集与编码](direct-bridge/video/capture/GameStreamCapture.swift) · [主机串流服务](direct-bridge/native-host/native_stream.py) · [会话与输入中继](direct-bridge/phone/server.py)
- [Mac 主机界面](direct-bridge/macos/UI) · [启动协调](direct-bridge/macos/startup) · [设备信任](direct-bridge/macos/trust)
- [iOS 会话](direct-bridge/ios/GenshinStream/Network/SessionController.swift) · [播放](direct-bridge/ios/GenshinStream/Media/NativeMedia.swift) · [手机 Metal 曝光](direct-bridge/ios/GenshinStream/Media/PhoneExposure.swift) · [录制](direct-bridge/ios/GenshinStream/Media/StreamRecorder.swift)
- [构建验证与已知限制](docs/checks.md)

本项目是非官方工具，与游戏发行方无关联。仓库不提供游戏文件、游戏美术、CrossOver 安装包、个人证书或已签名的客户端。请自行准备有权使用的软件和内容。
