# 构建验证与已知限制

发布快照在 Apple 芯片 Mac 上使用 macOS 27.3、Xcode 27.2、Python 3.14.6 检查。部署目标不代表所有旧系统都已验证。

| 检查 | 结果 |
| --- | --- |
| 从待提交文件导出的干净目录执行 build-mac.sh | 采集器、附近连接、USB 辅助程序和 Mac App 构建成功，主机本地签名检查通过 |
| iOS Release | 模拟器和未签名真机构建通过 |
| Mac 侧 Python 测试 | 下面列出的七组共 302 项通过 |
| 客户端会话与网络异常 | 144 项会话检查与 64 项网络检查通过，使用模拟响应 |

从 `direct-bridge` 目录运行以下命令复核。

```sh
for module in native-host phone session macos/startup macos/backend macos/trust research/background-input/focus-filter
do
  (cd "$module" && python3 -B -m unittest discover) || exit 1
done
./ios/Tests/run-input-recovery.sh
./ios/Tests/run-network-failure.sh
```

## 仍需在目标设备验证

- 本次没有用公开快照重新进行真实游戏、局域网观看、设备配对、USB、录制或安装签名的端到端验证。测试覆盖观看入口参数校验，未覆盖真实音视频输出。
- 手机曝光的处理队列有上限。开发阶段 Mac 合成素材短测曾出现启动时跳帧，第二次未复现。该结果不能用于推断 iPhone 的稳定帧率或耗电。
- 完整触控依赖游戏内接收端。公开的观看模式不发触控数据。浏览器和旧版 WebRTC 实验不属于快速开始路径。
- 如需反馈，请注明系统、设备型号、所选编码、处理位置以及复现步骤。不要附上会话链接、私钥、二维码或完整设备日志。
