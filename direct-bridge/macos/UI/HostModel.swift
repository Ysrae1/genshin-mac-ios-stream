import AppKit
import CoreGraphics
import Darwin
import Foundation
import ScreenCaptureKit
import Combine
#if !HOST_BRIDGE
import SwiftUI
#endif

struct HostChannel: Identifiable {
    let id: String
    var state = "inactive"
    var message = "开始串流后检查此通道。"

    var name: String { ["lan": "局域网", "nearby": "附近主机", "usb": "USB"][id] ?? id }
    var symbol: String { ["lan": "wifi", "nearby": "dot.radiowaves.left.and.right", "usb": "cable.connector"][id] ?? "link" }
    var title: String {
        switch state {
        case "ready": return "就绪 · 等待手机"
        case "waiting": return "等待手机"
        case "connected": return "已连接"
        case "error": return "故障"
        case "unavailable": return "未就绪"
        default: return "未启动"
        }
    }
#if !HOST_BRIDGE
    var color: Color {
        switch state {
        case "connected": return .green
        case "ready": return .accentColor
        case "error": return .red
        case "waiting": return .orange
        default: return .secondary
        }
    }
#endif
}

struct HostSnapshot {
    var state = "starting"
    var message = "正在检查原神运行状态…"
    var gameTitle: String?
    var resolution: String?
    var url: String?
    var expiresAt: Date?
    var externalOwner = false
    var channels = ["lan", "nearby", "usb"].map { HostChannel(id: $0) }

    static func decode(_ data: Data) -> HostSnapshot? {
        guard let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let state = json["state"] as? String,
              ["waiting_game", "needs_calibration", "ready", "starting", "pairing", "connected", "error", "stopped"].contains(state),
              let message = json["message"] as? String else { return nil }
        var snapshot = HostSnapshot(state: state, message: message)
        snapshot.gameTitle = json["game_title"] as? String
        snapshot.resolution = json["resolution"] as? String
        snapshot.url = json["url"] as? String
        snapshot.externalOwner = json["external_owner"] as? Bool ?? false
        if let channels = json["channels"] as? [String: [String: Any]] {
            snapshot.channels = snapshot.channels.map { channel in
                guard let value = channels[channel.id], let state = value["state"] as? String,
                      ["ready", "waiting", "connected", "error", "unavailable"].contains(state),
                      let message = value["message"] as? String else { return channel }
                return HostChannel(id: channel.id, state: state, message: message)
            }
        }
        if let timestamp = json["expires_at"] as? NSNumber {
            snapshot.expiresAt = Date(timeIntervalSince1970: timestamp.doubleValue)
        } else if let timestamp = json["expires_at"] as? String {
            snapshot.expiresAt = ISO8601DateFormatter().date(from: timestamp)
        }
        return snapshot
    }

    var validPairingAddress: Bool {
        guard let url, let parts = URLComponents(string: url),
              ["http", "https"].contains(parts.scheme?.lowercased() ?? ""),
              let host = parts.host, !host.isEmpty,
              let fragment = parts.fragment,
              let fragmentParts = URLComponents(string: "?" + fragment),
              let token = fragmentParts.queryItems?.first(where: { $0.name == "token" })?.value,
              !token.isEmpty else { return false }
        return !["localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]"].contains(host.lowercased())
    }

    func availablePairingURL(at now: Date) -> String? {
        guard ["pairing", "connected"].contains(state), validPairingAddress,
              let expiresAt, expiresAt > now else { return nil }
        return url
    }
}

@MainActor
final class HostModel: ObservableObject {
    @Published var snapshot = HostSnapshot()
    @Published var actionPending = false
    @Published var isClosing = false
    @Published var copyFeedback = false
    @Published var helperError: String?
    @Published private(set) var screenCapturePermissionGranted: Bool?
    @Published private(set) var screenCapturePermissionMessage: String?
    @Published private(set) var isRequestingScreenCapturePermission = false

    private var controller: Process?
    private var input: FileHandle?
    private var output: FileHandle?
    private var buffer = Data()
    private var quitCompletion: (() -> Void)?
    private var shutdownFallback: DispatchWorkItem?

    var canStart: Bool {
        !isClosing && !actionPending && !snapshot.externalOwner && controller?.isRunning == true &&
        (["ready", "stopped"].contains(snapshot.state) || (snapshot.state == "error" && snapshot.gameTitle != nil))
    }

    var canStop: Bool {
        !isClosing && !snapshot.externalOwner && controller?.isRunning == true && ["starting", "pairing", "connected"].contains(snapshot.state)
    }

    var canRequestScreenCapturePermission: Bool {
        !isClosing && !actionPending && !isRequestingScreenCapturePermission &&
        snapshot.state == "error" && screenCapturePermissionGranted == false
    }

    var title: String {
        if isClosing { return "正在结束串流" }
        switch snapshot.state {
        case "waiting_game": return "等待原神运行"
        case "needs_calibration": return "需要准备连接"
        case "ready": return "可以开始串流"
        case "starting": return "正在准备串流"
        case "pairing": return "等待手机连接"
        case "connected": return "手机已连接"
        case "error": return "暂时无法串流"
        case "stopped": return "串流已停止"
        default: return "正在检查"
        }
    }

#if !HOST_BRIDGE
    var statusColor: Color {
        switch snapshot.state {
        case "connected": return .green
        case "pairing", "ready": return .accentColor
        case "error": return .red
        case "needs_calibration": return .orange
        default: return .secondary
        }
    }
#endif

    func launch() {
        guard controller == nil, !isClosing else { return }
        guard let configURL = Bundle.main.url(forResource: "HostConfiguration", withExtension: "plist"),
              let data = try? Data(contentsOf: configURL),
              let config = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: String],
              let workspace = config["Workspace"], let python = config["Python"] else {
            fail("主机配置缺失，请重新构建此 App。")
            return
        }
        let script = URL(fileURLWithPath: workspace).appendingPathComponent("direct-bridge/macos/backend/controller.py")
        guard FileManager.default.fileExists(atPath: script.path), FileManager.default.isExecutableFile(atPath: python) else {
            fail("找不到串流服务或运行环境，请确认项目文件仍在原位置。")
            return
        }
        let process = Process()
        let stdinPipe = Pipe(), stdoutPipe = Pipe()
        process.executableURL = URL(fileURLWithPath: python)
        process.arguments = ["-u", script.path, "--workspace", workspace, "--passive-status"]
        process.currentDirectoryURL = URL(fileURLWithPath: workspace)
        process.standardInput = stdinPipe
        process.standardOutput = stdoutPipe
        // Pairing credentials are never written to a console or a file by the UI.
        process.standardError = FileHandle.nullDevice
        var environment = ProcessInfo.processInfo.environment
        environment["PYTHONUNBUFFERED"] = "1"
        // Read-only comparison with the controller/helper preflights. This does
        // not request access and is never used to bypass their own checks.
        environment["GENSHIN_HOST_UI_SCREEN_CAPTURE_PREFLIGHT"] = sampleScreenCapturePermission() ? "1" : "0"
        environment["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        process.environment = environment
        input = stdinPipe.fileHandleForWriting
        output = stdoutPipe.fileHandleForReading
        output?.readabilityHandler = { [weak self] handle in
            let incoming = handle.availableData
            DispatchQueue.main.async { self?.consume(incoming) }
        }
        process.terminationHandler = { [weak self] finished in
            let code = finished.terminationStatus
            DispatchQueue.main.async { self?.controllerEnded(code: code) }
        }
        controller = process
        do { try process.run() }
        catch {
            controller = nil
            output?.readabilityHandler = nil
            input = nil
            output = nil
            fail("无法启动串流服务，请检查项目文件后重试。")
        }
    }

    func send(_ command: String) {
        guard !isClosing else { return }
        if command == "refresh" { screenCapturePermissionMessage = nil }
        if controller == nil, command == "refresh" {
            snapshot = HostSnapshot()
            launch()
            return
        }
        actionPending = true
        copyFeedback = false
        if !write(command) { actionPending = false }
    }

    @discardableResult private func sampleScreenCapturePermission() -> Bool {
        let granted = CGPreflightScreenCaptureAccess()
        screenCapturePermissionGranted = granted
        return granted
    }

    func requestScreenCapturePermission() {
        guard canRequestScreenCapturePermission else { return }
        isRequestingScreenCapturePermission = true
        // This is called only by the explicit UI button, never by launch/refresh.
        _ = CGRequestScreenCaptureAccess()
        let preflightBefore = sampleScreenCapturePermission()
        screenCapturePermissionMessage = "正在检查此 App 的实际屏幕访问结果…"
        Task { @MainActor in
            defer { isRequestingScreenCapturePermission = false }
            var diagnostic: [String: Any] = ["ui_preflight_before": preflightBefore]
            let message: String
            do {
                // One explicit diagnostic in this host process. No SCStream or images.
                let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: false)
                diagnostic["sck_success"] = true
                diagnostic["window_count"] = content.windows.count
                message = "系统已允许读取窗口列表（\(content.windows.count) 个）；尚未启动采集。"
            } catch {
                let failure = error as NSError
                diagnostic["sck_success"] = false
                diagnostic["error_domain"] = failure.domain
                diagnostic["error_code"] = failure.code
                message = "窗口访问失败：\(failure.domain)（\(failure.code)）。如系统要求重开，请按提示操作。"
            }
            diagnostic["ui_preflight_after"] = sampleScreenCapturePermission()
            let saved = saveScreenCaptureAccessDiagnostic(diagnostic)
            // Do not launch a controller, game, capture, or stream for this action.
            if controller?.isRunning == true, !isClosing { send("refresh") }
            screenCapturePermissionMessage = message + (saved ? "" : " 诊断未能保存。")
        }
    }

    private func saveScreenCaptureAccessDiagnostic(_ diagnostic: [String: Any]) -> Bool {
        guard let configURL = Bundle.main.url(forResource: "HostConfiguration", withExtension: "plist"),
              let configData = try? Data(contentsOf: configURL),
              let config = try? PropertyListSerialization.propertyList(from: configData, format: nil) as? [String: String],
              let workspace = config["Workspace"],
              let data = try? JSONSerialization.data(withJSONObject: diagnostic, options: [.sortedKeys]) else { return false }
        let directory = URL(fileURLWithPath: workspace).appendingPathComponent("direct-bridge/macos/runtime", isDirectory: true)
        let target = directory.appendingPathComponent("last-ui-sck-access.json")
        let temporary = directory.appendingPathComponent(".ui-sck-access-\(UUID().uuidString).tmp")
        do {
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true,
                                                   attributes: [.posixPermissions: 0o700])
            let descriptor = Darwin.open(temporary.path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, mode_t(0o600))
            guard descriptor >= 0 else { return false }
            let handle = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
            defer {
                try? handle.close()
                try? FileManager.default.removeItem(at: temporary)
            }
            try handle.write(contentsOf: data)
            try handle.close()
            return Darwin.rename(temporary.path, target.path) == 0
        } catch {
            return false
        }
    }

    @discardableResult private func write(_ command: String) -> Bool {
        guard controller?.isRunning == true, let input else { return false }
        var payload: [String: Any] = ["command": command]
        if command == "refresh" {
            payload["ui_screen_capture_preflight"] = sampleScreenCapturePermission()
        }
        guard var data = try? JSONSerialization.data(withJSONObject: payload) else { return false }
        data.append(0x0A)
        do {
            try input.write(contentsOf: data)
            return true
        } catch {
            if !isClosing { fail("与串流服务的连接已中断，请点击刷新重试。") }
            return false
        }
    }

    private func consume(_ data: Data) {
        guard !data.isEmpty else { output?.readabilityHandler = nil; return }
        buffer.append(data)
        guard buffer.count <= 1_048_576 else {
            buffer.removeAll(keepingCapacity: false)
            if !isClosing { fail("串流服务返回了无法读取的状态，请停止后重试。") }
            return
        }
        while let newline = buffer.firstIndex(of: 0x0A) {
            let line = Data(buffer[..<newline])
            buffer.removeSubrange(...newline)
            if let state = HostSnapshot.decode(line), !isClosing {
                snapshot = state
                actionPending = false
            }
        }
    }

    private func controllerEnded(code: Int32) {
        output?.readabilityHandler = nil
        try? output?.close()
        try? input?.close()
        output = nil
        input = nil
        controller = nil
        buffer.removeAll(keepingCapacity: false)
        actionPending = false
        shutdownFallback?.cancel()
        shutdownFallback = nil
        if isClosing {
            let completion = quitCompletion
            quitCompletion = nil
            completion?()
        } else {
            fail(code == 0 ? "串流服务已结束，点击刷新可重新检查。" : "串流服务已中断，点击刷新可重新检查。")
        }
    }

    func copyLink(at now: Date) {
        guard let url = snapshot.availablePairingURL(at: now) else { return }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(url, forType: .string)
        copyFeedback = true
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in self?.copyFeedback = false }
    }

    func openGameHelper() {
        helperError = nil
        guard let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.iven.macgametoolbox") else {
            helperError = "没有找到游戏助手。请正常打开原神，然后回到这里刷新。"
            return
        }
        let configuration = NSWorkspace.OpenConfiguration()
        configuration.activates = true
        NSWorkspace.shared.openApplication(at: url, configuration: configuration) { [weak self] _, error in
            if error != nil {
                DispatchQueue.main.async { self?.helperError = "游戏助手未能打开。请正常打开原神，然后刷新。" }
            }
        }
    }

    func shutDown(completion: @escaping () -> Void) {
        guard !isClosing else { return }
        isClosing = true
        quitCompletion = completion
        snapshot.url = nil
        snapshot.expiresAt = nil
        guard let controller, controller.isRunning else {
            quitCompletion = nil
            completion()
            return
        }
        _ = write("quit")
        try? input?.close()
        input = nil
        let fallback = DispatchWorkItem { [weak self, weak controller] in
            guard let self, self.isClosing, let controller, controller.isRunning else { return }
            // SIGTERM is handled by the controller's own cleanup path. Never SIGKILL it,
            // signal a process group, or touch any process not launched by this model.
            controller.terminate()
        }
        shutdownFallback = fallback
        DispatchQueue.main.asyncAfter(deadline: .now() + 8, execute: fallback)
    }

    private func fail(_ message: String) {
        snapshot = HostSnapshot(state: "error", message: message)
        actionPending = false
    }
}
