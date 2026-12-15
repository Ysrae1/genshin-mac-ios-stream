import AppKit
import Foundation
import Combine
#if HOST_BRIDGE
import ServiceManagement
#else
import SwiftUI
#endif

struct TrustedDevice: Identifiable {
    let id: String
    let name: String
}
struct PairingRequest: Identifiable {
    let id: String
    let name: String
    let code: String
}

/// Only fixed local commands are accepted; device keys and stream credentials
/// are never sent to this view model or printed to a console.
@MainActor final class StartupModel: ObservableObject {
    @Published var busy = false
    @Published var message = "一键准备游戏和串流；已有会话会直接复用。"
    @Published var trustMessage = "正在准备设备连接…"
    @Published var serviceReady = false
    @Published var pairingOpen = false
    @Published var requests: [PairingRequest] = []
    @Published var devices: [TrustedDevice] = []
    @Published var needsAccessibility = false
    @Published var ownsStream = false
    @Published var invitation: TrustInvitation?
    @Published var invitationMessage = "正在准备这台 Mac 的配对地址…"
    @Published var invitationCopied = false
    #if HOST_BRIDGE
    @Published private(set) var remoteLaunchStatus = "unavailable"
    @Published private(set) var remoteLaunchError = ""
    private lazy var remoteAgent: SMAppService? = {
        let name = "local.genshin.streamhost.receiver.plist"
        let plist = Bundle.main.bundleURL.appendingPathComponent("Contents/Library/LaunchAgents/" + name)
        guard FileManager.default.fileExists(atPath: plist.path) else { return nil }
        return SMAppService.agent(plistName: name)
    }()
    #endif
    private let invitationResolver = TrustInvitationResolver()
    private var service: Process?
    private var startup: Process?
    private var timer: Timer?
    private var polling = false
    private var pollingStreamStatus = false
    private var claimingRemoteStart = false
    private var closing = false
    private var config: (workspace: String, python: String)?
    var onPrepared: (() -> Void)?

    func launch() {
        guard config == nil else { return }
        guard let url = Bundle.main.url(forResource: "HostConfiguration", withExtension: "plist"),
              let data = try? Data(contentsOf: url),
              let values = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: String],
              let workspace = values["Workspace"], let python = values["Python"] else {
            trustMessage = "主机配置缺失。"; return
        }
        config = (workspace, python)
        invitationResolver.onChange = { [weak self] invitation in
            guard let self else { return }
            if self.invitation != invitation { self.invitationCopied = false }
            self.invitation = invitation
            self.invitationMessage = invitation == nil ? "正在准备这台 Mac 的配对地址…" : "配对不需要启动原神或捕获窗口。"
        }
        invitationResolver.onError = { [weak self] message in self?.invitationMessage = message }
        Task {
            await refreshTrust()
            await refreshStreamStatus()
        }
        timer = Timer.scheduledTimer(withTimeInterval: 3, repeats: true) { [weak self] _ in
            Task { @MainActor in
                await self?.refreshTrust()
                await self?.refreshStreamStatus()
            }
        }
    }

    private func process(script: String, arguments: [String]) -> Process? {
        guard let config else { return nil }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: config.python)
        process.arguments = ["-u", config.workspace + "/direct-bridge/" + script,
                             "--workspace", config.workspace] + arguments
        process.currentDirectoryURL = URL(fileURLWithPath: config.workspace)
        process.standardInput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        env["GS_DISABLE_MOTION"] = "1"
        if let helper = Bundle.main.url(forAuxiliaryExecutable: "GameHelperAX") {
            env["GENSHIN_GAME_HELPER_AX"] = helper.path
        }
        process.environment = env
        return process
    }

    private func startService() {
        guard !closing, service == nil,
              let process = process(script: "macos/trust/service.py", arguments: ["serve", "--app-owner", String(ProcessInfo.processInfo.processIdentifier)]) else { return }
        #if HOST_BRIDGE
        if remoteLaunchStatus == "enabled" { return }
        #endif
        process.standardOutput = FileHandle.nullDevice
        process.terminationHandler = { [weak self] _ in
            Task { @MainActor in
                guard let self, !self.closing else { return }
                self.service = nil; self.serviceReady = false
                self.invitationResolver.stop()
                self.trustMessage = "设备连接服务已停止，可重新打开主机检查。"
            }
        }
        do { try process.run(); service = process }
        catch { trustMessage = "设备连接服务未能启动。" }
    }

    func startGame() {
        guard !claimingRemoteStart else { return }
        runStartup(arguments: ["--json"])
    }

    func stopStream() {
        guard ownsStream, !claimingRemoteStart else { return }
        runStartup(arguments: ["--json", "--stop"])
    }

    private func runStartup(arguments: [String], remoteRequest: String? = nil) {
        guard !busy, !closing,
              let process = process(script: "macos/startup/launch.py", arguments: arguments) else {
            reportRemoteStart(remoteRequest, succeeded: false)
            return
        }
        busy = true; needsAccessibility = false
        message = "正在检查现有游戏与串流…"
        let pipe = Pipe()
        process.standardOutput = pipe
        startup = process
        do { try process.run() }
        catch {
            busy = false; message = "无法启动一键准备流程。"; startup = nil
            reportRemoteStart(remoteRequest, succeeded: false)
            return
        }
        Task.detached { [weak self] in
            guard let self else { return }
            let handle = pipe.fileHandleForReading
            var buffer = Data()
            while true {
                let data = handle.availableData
                if data.isEmpty { break }
                buffer.append(data)
                if buffer.count > 262144 { buffer.removeAll(); continue }
                while let newline = buffer.firstIndex(of: 10) {
                    let line = Data(buffer[..<newline]); buffer.removeSubrange(...newline)
                    guard let json = try? JSONSerialization.jsonObject(with: line) as? [String: Any] else { continue }
                    let message = json["message"] as? String
                    let code = json["error"] as? String ?? json["code"] as? String
                    await MainActor.run {
                        if let message { self.message = message }
                        if code == "needs_accessibility" { self.needsAccessibility = true }
                    }
                }
            }
            process.waitUntilExit()
            await MainActor.run {
                self.busy = false; self.startup = nil
                let succeeded = process.terminationStatus == 0
                if succeeded { self.onPrepared?() }
                self.reportRemoteStart(remoteRequest, succeeded: succeeded)
            }
        }
    }

    private func reportRemoteStart(_ request: String?, succeeded: Bool) {
        guard let request else { return }
        Task {
            _ = await trustCommand("finish-start", arguments: ["--request-id", request, "--outcome", succeeded ? "success" : "failed"])
        }
    }

    #if HOST_BRIDGE
    private func refreshRemoteLaunchStatus() {
        let status: String
        switch remoteAgent?.status {
        case .some(.enabled): status = "enabled"
        case .some(.requiresApproval): status = "approval"
        case .some(.notRegistered): status = "disabled"
        default: status = "unavailable"
        }
        if remoteLaunchStatus != status { remoteLaunchStatus = status }
    }

    func setRemoteLaunch(enabled: Bool) {
        guard let remoteAgent, !closing else { return }
        remoteLaunchError = ""
        do {
            if enabled {
                if remoteAgent.status != .enabled && remoteAgent.status != .requiresApproval { try remoteAgent.register() }
            } else if remoteAgent.status == .enabled || remoteAgent.status == .requiresApproval {
                try remoteAgent.unregister()
            }
        } catch {
            remoteLaunchError = enabled ? "无法启用后台接收器。" : "无法关闭后台接收器。"
        }
        refreshRemoteLaunchStatus()
        Task { await refreshTrust() }
    }

    func openBackgroundSettings() { SMAppService.openSystemSettingsLoginItems() }
    #endif

    private func trustCommand(_ command: String, arguments: [String] = []) async -> [String: Any]? {
        guard !closing, let process = process(script: "macos/trust/service.py", arguments: [command] + arguments) else { return nil }
        return await Task.detached {
            let pipe = Pipe(); process.standardOutput = pipe
            do { try process.run() } catch { return nil }
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()
            guard process.terminationStatus == 0, data.count <= 65536 else { return nil }
            return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        }.value
    }

    func refreshTrust() async {
        guard !polling, !closing else { return }
        polling = true; defer { polling = false }
        #if HOST_BRIDGE
        refreshRemoteLaunchStatus()
        #endif
        // Publish trust/pairing before querying the optional game state. Neither
        // this status nor the invitation depends on a captured game window.
        guard let result = await trustCommand("status") else {
            serviceReady = false; invitationResolver.stop()
            invitationMessage = "设备连接服务尚未就绪，准备好后即可配对。"
            startService()
            return
        }
        serviceReady = true
        if let hostID = result["host_id"] as? String, TrustInvitation.validHostID(hostID) {
            invitationResolver.start(hostID: hostID)
        } else {
            invitationResolver.stop()
            invitationMessage = "暂时无法读取本机证书，请稍后刷新。"
        }
        let pending = result["pending"] as? [[String: Any]] ?? []
        requests = pending.compactMap { item in
            guard let id = item["pair_id"] as? String, let name = item["name"] as? String,
                  let code = item["code"] as? String else { return nil }
            return PairingRequest(id: id, name: name, code: code)
        }
        devices = (result["devices"] as? [[String: Any]] ?? []).compactMap { item in
            guard let id = item["device_id"] as? String, let name = item["name"] as? String else { return nil }
            return TrustedDevice(id: id, name: name)
        }
        pairingOpen = (result["pairing_open"] as? Bool) ?? false
        trustMessage = pairingOpen ? "配对窗口已打开，有效期 120 秒。iPhone 可使用证书、扫码或地址方式配对；核对相同六位码后允许。" : "配对只建立设备信任。完成后，在 iPhone 点“连接游戏”才会启动游戏与串流。"
        if result["remote_start_pending"] as? Bool == true, !busy, !closing {
            claimingRemoteStart = true
            let claim = await trustCommand("claim-start")
            claimingRemoteStart = false
            if let request = claim?["request_id"] as? String { runStartup(arguments: ["--json"], remoteRequest: request) }
        }
    }

    /// This status reads processes and existing authenticated sessions only.
    /// It must never enumerate capture windows or trigger a UI refresh command.
    private func refreshStreamStatus() async {
        guard !pollingStreamStatus, !closing else { return }
        pollingStreamStatus = true; defer { pollingStreamStatus = false }
        if let probe = process(script: "macos/startup/launch.py", arguments: ["--status", "--json"]) {
            let status: [String: Any]? = await Task.detached {
                let output = Pipe(); probe.standardOutput = output
                do { try probe.run() } catch { return nil }
                let data = output.fileHandleForReading.readDataToEndOfFile()
                probe.waitUntilExit()
                guard data.count <= 65536 else { return nil }
                return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
            }.value
            ownsStream = status?["startup_owned"] as? Bool ?? false
        }
    }

    func refreshInvitation() {
        invitationResolver.stop()
        Task { await refreshTrust() }
    }

    func copyInvitation() {
        guard let invitation else { return }
        NSPasteboard.general.clearContents()
        invitationCopied = NSPasteboard.general.setString(invitation.url.absoluteString, forType: .string)
    }

    func control(_ command: String, arguments: [String] = []) {
        Task {
            if await trustCommand(command, arguments: arguments) == nil {
                trustMessage = "操作未完成，请刷新后重试。"
            }
            await refreshTrust()
        }
    }

    func openAccessibilitySettings() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility") {
            NSWorkspace.shared.open(url)
        }
    }

    func shutDown() {
        closing = true; timer?.invalidate(); timer = nil
        invitationResolver.stop()
        // Only processes created by this model. The startup coordinator handles
        // cancellation/restoration itself; no game or CrossOver process is signalled.
        if startup?.isRunning == true { startup?.terminate() }
        if service?.isRunning == true { service?.terminate() }
    }
}

#if !HOST_BRIDGE
struct StartupView: View {
    @ObservedObject var model: StartupModel

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack(spacing: 8) {
                Label("已信任的 iPhone", systemImage: "checkmark.shield")
                    .font(.system(size: 14, weight: .semibold))
                Text("\(model.devices.count)")
                    .font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary)
                Spacer()
            }
            if model.devices.isEmpty {
                Text("还没有已信任设备。先在上方选择一种方式完成配对。")
                    .font(.system(size: 12)).foregroundStyle(.secondary)
            }
            ForEach(model.devices) { device in
                HStack(spacing: 12) {
                    Image(systemName: "iphone.gen3").font(.system(size: 20)).foregroundStyle(.secondary)
                    VStack(alignment: .leading, spacing: 4) {
                        Text(device.name).font(.system(size: 13, weight: .medium))
                        Text("已信任").font(.system(size: 11)).foregroundStyle(.secondary)
                    }
                    Spacer()
                    Button("撤销信任") { model.control("revoke", arguments: ["--device-id", device.id]) }
                        .hostButtonStyle().font(.system(size: 12))
                }.padding(.vertical, 3)
            }
            if !model.devices.isEmpty {
                Text("撤销后将禁止后续认证；若要让本次连接也立即失效，请同时停止串流。")
                    .font(.system(size: 11)).foregroundStyle(.secondary)
            }
        }.padding(20).hostCard()
    }
}
#endif
