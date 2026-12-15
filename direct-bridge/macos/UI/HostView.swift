import AppKit
import CoreImage.CIFilterBuiltins
import SwiftUI

private enum HostPairingMethod: String, CaseIterable, Identifiable, Hashable {
    case certificate = "证书连接", scan = "扫码连接", address = "地址连接"
    var id: String { rawValue }
}

/// Native sibling of the iPhone UISegmentedControl. AppKit owns its material,
/// selection thumb, pointer tracking, keyboard navigation and accessibility.
private struct HostPairingSelector: NSViewRepresentable {
    @Binding var selection: HostPairingMethod

    final class Coordinator: NSObject {
        var selection: Binding<HostPairingMethod>
        init(_ selection: Binding<HostPairingMethod>) { self.selection = selection }
        @objc func changed(_ control: NSSegmentedControl) {
            let values = HostPairingMethod.allCases
            guard values.indices.contains(control.selectedSegment) else { return }
            selection.wrappedValue = values[control.selectedSegment]
        }
    }

    func makeCoordinator() -> Coordinator { Coordinator($selection) }

    final class Container: NSView {
        let control: NSSegmentedControl
        init(control: NSSegmentedControl) {
            self.control = control
            super.init(frame: .zero)
            control.translatesAutoresizingMaskIntoConstraints = false
            addSubview(control)
            NSLayoutConstraint.activate([
                control.leadingAnchor.constraint(equalTo: leadingAnchor),
                control.trailingAnchor.constraint(equalTo: trailingAnchor),
                control.centerYAnchor.constraint(equalTo: centerYAnchor)
            ])
        }
        required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }
    }

    func makeNSView(context: Context) -> Container {
        let control = NSSegmentedControl(
            labels: HostPairingMethod.allCases.map(\.rawValue), trackingMode: .selectOne,
            target: context.coordinator, action: #selector(Coordinator.changed(_:)))
        control.segmentStyle = .rounded
        control.segmentDistribution = .fillEqually
        if #available(macOS 26.0, *) { control.controlSize = .extraLarge }
        else { control.controlSize = .large }
        control.font = .systemFont(ofSize: 12, weight: .medium)
        control.selectedSegmentBezelColor = NSColor(red: 57 / 255, green: 210 / 255, blue: 247 / 255, alpha: 1)
        if #available(macOS 26.0, *) { control.borderShape = .capsule }
        if #available(macOS 27.0, *) { control.role = .valueSelection }
        control.setAccessibilityLabel("连接方式")
        control.setContentHuggingPriority(.defaultLow, for: .horizontal)
        return Container(control: control)
    }

    func updateNSView(_ view: Container, context: Context) {
        let control = view.control
        context.coordinator.selection = $selection
        let selected = HostPairingMethod.allCases.firstIndex(of: selection) ?? 0
        if control.selectedSegment != selected { control.selectedSegment = selected }
    }
}

struct HostView: View {
    @ObservedObject var model: HostModel
    @ObservedObject var startup: StartupModel
    @State private var pairingMethod = HostPairingMethod.certificate
    @State private var actionUsesStartup: Bool?

    var body: some View {
        VStack(spacing: 0) {
            header
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    TrustPairingView(model: startup, method: $pairingMethod)
                    gameControls
                    StartupView(model: startup)
                    diagnostics
                }.padding(.horizontal, 24).padding(.top, 8).padding(.bottom, 20)
            }
        }
        .tint(HostAppearance.accent)
        .background(HostFrostedBackground().ignoresSafeArea())
    }

    private var header: some View {
        HStack(spacing: 10) {
            Image(nsImage: NSApp.applicationIconImage)
                .resizable().interpolation(.high).frame(width: 32, height: 32)
            Text("原神串流主机").font(.system(size: 17, weight: .semibold))
            Spacer(minLength: 12)
            HStack(spacing: 7) {
                statusBadge("iPhone " + phoneStatus, active: model.snapshot.state == "connected")
                statusBadge("原神 " + gameStatus, active: model.snapshot.gameTitle != nil && !startup.busy)
            }
            Button { model.send("refresh"); startup.refreshInvitation() } label: {
                Image(systemName: "arrow.clockwise").frame(width: 14, height: 14)
            }
            .hostToolbarButtonStyle()
            .disabled(model.isClosing || model.actionPending)
            .keyboardShortcut("r", modifiers: .command)
            .help("刷新主机状态与配对地址")
            .accessibilityLabel("刷新主机状态与配对地址")
        }.padding(.horizontal, 24).padding(.top, 10).padding(.bottom, 14)
    }

    private var gameControls: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 10) {
                Button {
                    actionUsesStartup = true
                    startup.startGame()
                } label: {
                    Label("启动原神并串流", systemImage: "play.fill")
                }.hostButtonStyle(prominent: true).disabled(startup.busy)
                Button {
                    actionUsesStartup = startup.ownsStream
                    startup.ownsStream ? startup.stopStream() : model.send("stop")
                } label: {
                    Label("停止串流", systemImage: "stop.fill")
                }.hostButtonStyle()
                    .disabled(startup.busy || (!startup.ownsStream && !model.canStop))
                Spacer()
                if startup.needsAccessibility {
                    Button("打开辅助功能设置") { startup.openAccessibilitySettings() }
                        .hostButtonStyle()
                }
            }
            if startup.busy {
                HStack(alignment: .top, spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text(startup.message).font(.system(size: 12)).foregroundStyle(.secondary)
                }
            } else if model.snapshot.state == "error" {
                Label(model.snapshot.message, systemImage: "exclamationmark.circle")
                    .font(.system(size: 12)).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            } else if let actionUsesStartup {
                Text(actionUsesStartup ? startup.message : model.snapshot.message)
                    .font(.system(size: 12)).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }.padding(.horizontal, 4).padding(.vertical, 2)
    }

    private var phoneStatus: String {
        if model.snapshot.state == "connected" { return "已连接" }
        if !startup.requests.isEmpty { return "待确认" }
        if startup.pairingOpen { return "待配对" }
        return "未连接"
    }

    private var gameStatus: String {
        if startup.busy { return "准备中" }
        if model.snapshot.gameTitle != nil { return "运行中" }
        if model.snapshot.state == "waiting_game" { return "未启动" }
        return "待检查"
    }

    private func statusBadge(_ title: String, active: Bool) -> some View {
        HStack(spacing: 6) {
            Circle().fill(active ? HostAppearance.accent : Color.secondary.opacity(0.55))
                .frame(width: 6, height: 6)
            Text(title).font(.system(size: 11, weight: .medium)).lineLimit(1)
        }.padding(.horizontal, 10)
            .frame(height: HostAppearance.toolbarControlHeight)
            .hostGlassBadge()
    }

    private var diagnostics: some View {
        DisclosureGroup {
            VStack(alignment: .leading, spacing: 16) {
                Text(model.title).font(.system(size: 13, weight: .semibold))
                Text(model.isClosing ? "正在停止串流，原神会继续运行。" : model.snapshot.message)
                    .font(.system(size: 12)).foregroundStyle(.secondary)
                if let resolution = model.snapshot.resolution {
                    Text(resolution).font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary)
                }
                if model.snapshot.externalOwner {
                    Text(startup.ownsStream ? "本次一键启动的串流由这里管理。" : "当前串流由原启动入口管理，退出此 App 不会停止它。")
                        .font(.system(size: 12)).foregroundStyle(.secondary)
                }
                Divider()
                ForEach(orderedChannels) { channel in
                    HStack(alignment: .top, spacing: 11) {
                        Image(systemName: channel.symbol).frame(width: 22).foregroundStyle(.secondary)
                        VStack(alignment: .leading, spacing: 4) {
                            HStack {
                                Text(channel.name).font(.system(size: 12, weight: .medium))
                                Spacer()
                                Text(channel.title).font(.system(size: 11)).foregroundStyle(channel.color)
                            }
                            Text(channel.message).font(.system(size: 11)).foregroundStyle(.secondary)
                        }
                    }
                }
                Text("通道就绪不代表手机已连接；附近路径由系统选择。")
                    .font(.system(size: 11)).foregroundStyle(.secondary)
                if model.snapshot.state == "error", model.screenCapturePermissionGranted == false {
                    Button("请求屏幕录制权限") { model.requestScreenCapturePermission() }
                        .hostButtonStyle().disabled(!model.canRequestScreenCapturePermission)
                }
                if let message = model.screenCapturePermissionMessage {
                    Text(message).font(.system(size: 12)).foregroundStyle(.secondary)
                }
                Button("打开游戏助手") { model.openGameHelper() }
                    .hostButtonStyle().disabled(model.isClosing)
                if let error = model.helperError {
                    Text(error).font(.system(size: 12)).foregroundStyle(.secondary)
                }
                Text(startup.message).font(.system(size: 12)).foregroundStyle(.secondary)
                Text(startup.trustMessage).font(.system(size: 12)).foregroundStyle(.secondary)
                Text("关闭窗口保持待机；停止串流会保留原神。")
                    .font(.system(size: 11)).foregroundStyle(.secondary)
                TimelineView(.periodic(from: .now, by: 1)) { timeline in
                    if model.snapshot.availablePairingURL(at: timeline.date) != nil {
                        DisclosureGroup("旧版临时串流链接") {
                            PairingView(snapshot: model.snapshot, now: timeline.date,
                                        copied: model.copyFeedback, copy: { model.copyLink(at: Date()) })
                        }
                    }
                }
            }.padding(.top, 14)
        } label: {
            Label("连接详情与诊断", systemImage: "slider.horizontal.3")
                .font(.system(size: 12, weight: .medium)).foregroundStyle(.secondary)
        }.padding(.horizontal, 4).padding(.vertical, 6)
    }

    private var orderedChannels: [HostChannel] {
        let order = ["usb": 0, "nearby": 1, "lan": 2]
        return model.snapshot.channels.sorted { order[$0.id, default: 3] < order[$1.id, default: 3] }
    }
}

private struct TrustPairingView: View {
    @ObservedObject var model: StartupModel
    @Binding var method: HostPairingMethod

    var body: some View {
        HStack(alignment: .center, spacing: 24) {
            VStack(alignment: .leading, spacing: 18) {
                Label("连接 iPhone", systemImage: "iphone.and.arrow.forward")
                    .font(.system(size: 15, weight: .semibold))
                HostPairingSelector(selection: $method)
                    .frame(maxWidth: 360).frame(height: HostAppearance.toolbarControlHeight)
                VStack(alignment: .leading, spacing: 6) {
                    Text(methodTitle).font(.system(size: 13, weight: .medium))
                    Text(methodDescription).font(.system(size: 12)).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Button(model.pairingOpen ? "结束配对" : pairingActionTitle) {
                    model.control(model.pairingOpen ? "close-pairing" : "open-pairing")
                }.hostButtonStyle(prominent: !model.pairingOpen).disabled(!model.serviceReady)
                Text(model.pairingOpen ? "配对已开放 · 在两端核对六位码" : "仅首次配对需要允许；已信任的 iPhone 可直接连接。")
                    .font(.system(size: 11)).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }.frame(maxWidth: .infinity, alignment: .leading)
            pairingContent.frame(width: 280, alignment: .center)
        }.padding(20).hostCard()
    }

    private var methodTitle: String {
        switch method {
        case .certificate: return "一次信任，之后直接连接"
        case .scan: return "一扫找到这台 Mac"
        case .address: return "通过地址准确连接"
        }
    }

    private var methodDescription: String {
        switch method {
        case .certificate: return "在 iPhone 选择“证书连接”，发现并选择这台 Mac。"
        case .scan: return "在 iPhone 选择“扫码连接”，对准右侧二维码。"
        case .address: return "复制右侧地址，粘贴到 iPhone 的“地址连接”输入框。"
        }
    }

    private var pairingActionTitle: String {
        switch method {
        case .certificate: return "配对新 iPhone"
        case .scan: return "允许扫码配对"
        case .address: return "允许地址配对"
        }
    }

    @ViewBuilder
    private var pairingContent: some View {
        if !model.requests.isEmpty {
            VStack(spacing: 18) {
                ForEach(model.requests) { request in
                    pairingRequest(request)
                    if request.id != model.requests.last?.id { Divider() }
                }
            }
        } else {
            switch method {
            case .certificate:
                VStack(spacing: 12) {
                    Image(systemName: "iphone.gen3").font(.system(size: 30)).foregroundStyle(.secondary)
                    Text("等待配对请求").font(.system(size: 13, weight: .medium))
                    Text("iPhone 发起配对后，\n在这里核对六位码。")
                        .font(.system(size: 12)).foregroundStyle(.secondary).multilineTextAlignment(.center)
                }
            case .scan:
                if let invitation = model.invitation, let qr = QRCode.image(invitation.url.absoluteString) {
                    Image(nsImage: qr.image).resizable().interpolation(.none)
                        .frame(width: qr.displaySize, height: qr.displaySize)
                        .frame(width: 140, height: 140).padding(10)
                        .background(.white, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                        .accessibilityLabel("这台 Mac 的配对二维码")
                } else { invitationUnavailable }
            case .address:
                if let invitation = model.invitation {
                    HStack(alignment: .center, spacing: 8) {
                        Text(invitation.url.absoluteString)
                            .font(.system(size: 11, design: .monospaced)).textSelection(.enabled)
                            .fixedSize(horizontal: false, vertical: true)
                            .frame(maxWidth: .infinity, alignment: .leading).padding(10)
                            .background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                            .accessibilityLabel("这台 Mac 的配对地址")
                        Button { model.copyInvitation() } label: {
                            Image(systemName: model.invitationCopied ? "checkmark" : "doc.on.doc")
                                .frame(width: 14, height: 14)
                        }.hostToolbarButtonStyle()
                            .help(model.invitationCopied ? "已复制配对地址" : "复制配对地址")
                            .accessibilityLabel(model.invitationCopied ? "已复制配对地址" : "复制配对地址")
                    }
                } else { invitationUnavailable }
            }
        }
    }

    private func pairingRequest(_ request: PairingRequest) -> some View {
        VStack(spacing: 9) {
            Text(request.name).font(.system(size: 13, weight: .medium))
                .multilineTextAlignment(.center)
            Text(request.code).font(.system(size: 27, weight: .semibold, design: .monospaced))
                .tracking(3).accessibilityLabel("配对验证码 " + request.code)
            Text("确认 iPhone 显示相同六位码后允许。")
                .font(.system(size: 11)).foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
            HStack(spacing: 8) {
                Button("号码相同，允许") {
                    model.control("approve", arguments: ["--pair-id", request.id, "--code", request.code])
                }.hostButtonStyle(prominent: true)
                Button("拒绝") { model.control("deny", arguments: ["--pair-id", request.id]) }
                    .hostButtonStyle()
            }
        }
    }

    private var invitationUnavailable: some View {
        VStack(spacing: 12) {
            Image(systemName: "link").font(.system(size: 26)).foregroundStyle(.secondary)
            Text(model.invitationMessage).font(.system(size: 12)).foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
            Button("刷新配对地址") { model.refreshInvitation() }
                .hostButtonStyle().disabled(!model.serviceReady)
        }
    }
}

private struct PairingView: View {
    let snapshot: HostSnapshot
    let now: Date
    let copied: Bool
    let copy: () -> Void

    private var availableURL: String? { snapshot.availablePairingURL(at: now) }
    private var countdown: String {
        guard let date = snapshot.expiresAt else { return "" }
        let seconds = max(0, Int(ceil(date.timeIntervalSince(now))))
        if seconds >= 3600 { return "剩余 \(seconds / 3600) 小时 \((seconds % 3600) / 60) 分钟" }
        return String(format: "剩余 %02d:%02d", seconds / 60, seconds % 60)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Label("旧版临时串流链接", systemImage: "link")
                    .font(.system(size: 15, weight: .semibold))
                Spacer()
                if availableURL != nil {
                    Text(countdown).monospacedDigit().font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }
            }

            if let url = availableURL {
                HStack(alignment: .top, spacing: 19) {
                    VStack(alignment: .leading, spacing: 13) {
                        Text("在 iPhone「原神串流」中点“扫码连接”，或粘贴下方完整链接。")
                            .font(.system(size: 13)).fixedSize(horizontal: false, vertical: true)
                        Text(url)
                            .font(.system(size: 11, design: .monospaced))
                            .textSelection(.enabled)
                            .fixedSize(horizontal: false, vertical: true)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(11)
                            .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 9, style: .continuous))
                            .accessibilityLabel("完整配对链接")
                            .accessibilityValue(url)
                        Button(action: copy) {
                            Label(copied ? "已复制完整链接" : "复制完整链接", systemImage: copied ? "checkmark" : "doc.on.doc")
                        }.hostButtonStyle(prominent: true)
                        Text("链接包含本次连接凭据，请仅在自己的设备上使用。")
                            .font(.system(size: 11)).foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    VStack(spacing: 8) {
                        if let qr = QRCode.image(url) {
                            Image(nsImage: qr.image).resizable().interpolation(.none)
                                .frame(width: qr.displaySize, height: qr.displaySize)
                                .frame(width: 140, height: 140).padding(10)
                                .background(.white, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                                .accessibilityLabel("本次完整链接的二维码")
                        }
                        Text("在 iPhone 原神串流中\n点“扫码连接”")
                            .font(.system(size: 11)).foregroundStyle(.secondary)
                            .multilineTextAlignment(.center)
                    }.frame(width: 160)
                }
            } else {
                HStack(alignment: .top, spacing: 12) {
                    Image(systemName: "link").font(.system(size: 24)).foregroundStyle(.tertiary).frame(width: 35)
                    VStack(alignment: .leading, spacing: 6) {
                        Text(unavailableTitle).font(.system(size: 13, weight: .medium))
                        Text(unavailableMessage).font(.system(size: 12)).foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    Spacer(minLength: 0)
                }.padding(.vertical, 9)
            }
        }.padding(20).hostCard()
    }

    private var unavailableTitle: String {
        if snapshot.url != nil && !snapshot.validPairingAddress { return "手机连接地址暂不可用" }
        if snapshot.expiresAt.map({ $0 <= now }) == true { return "配对链接已过期" }
        return "开始串流后显示配对信息"
    }

    private var unavailableMessage: String {
        if snapshot.url != nil && !snapshot.validPairingAddress {
            return "当前地址无法供 iPhone 配对，请完成手机连接设置后重新开始。"
        }
        if snapshot.expiresAt.map({ $0 <= now }) == true {
            return "停止串流后重新开始，即可获得新的完整链接。"
        }
        if snapshot.state == "waiting_game" {
            return "请先在 Mac 上正常打开原神，再回来刷新并开始串流。"
        }
        return "服务准备好后，这里会显示完整链接、二维码与剩余有效期。"
    }
}

private enum QRCode {
    struct Result {
        let image: NSImage
        let displaySize: CGFloat
    }
    static func image(_ string: String) -> Result? {
        let filter = CIFilter.qrCodeGenerator()
        filter.message = Data(string.utf8)
        filter.correctionLevel = "M"
        guard let image = filter.outputImage else { return nil }
        let scaled = image.transformed(by: CGAffineTransform(scaleX: 6, y: 6))
        guard let bitmap = CIContext().createCGImage(scaled, from: scaled.extent) else { return nil }
        let displaySize = image.extent.width * max(1, floor(140 / image.extent.width))
        return Result(image: NSImage(cgImage: bitmap, size: NSSize(width: bitmap.width, height: bitmap.height)), displaySize: displaySize)
    }
}
