// Codex, 2026-11-07. Operates only the existing Mac Game Toolbox 4.0.5 GUI.
// No XPC calls, system-file access, input injection or authorization requests.
import AppKit
import ApplicationServices
import Darwin
import Foundation

struct HelperFailure: Error {
    let code: String
    let message: String
}

let toolboxURL = URL(fileURLWithPath: "/Applications/Mac 游戏工具箱.app")
let toolboxID = "com.iven.macgametoolbox"
let expectedVersion = "4.0.5"
let startLabels: Set<String> = ["Start", "开始运行", "開始執行"]
let cancelLabels: Set<String> = ["Cancel and Restore Hosts", "Cancel and Restore", "取消并恢复 hosts", "取消並還原 hosts", "取消并恢复", "取消並還原"]

func emit(_ state: String, code: String? = nil, message: String) {
    var value = ["state": state, "message": message]
    if let code { value["code"] = code }
    if let data = try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys]),
       let text = String(data: data, encoding: .utf8) {
        print(text)
        fflush(stdout)
    }
}

func preflight() throws {
    guard let bundle = Bundle(url: toolboxURL), bundle.bundleIdentifier == toolboxID,
          bundle.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String == expectedVersion else {
        throw HelperFailure(code: "helper_version_mismatch", message: "未找到已验证的 Mac 游戏工具箱 4.0.5，未执行辅助。")
    }
    guard AXIsProcessTrusted() else {
        throw HelperFailure(code: "needs_accessibility", message: "一键操作游戏助手需要此串流主机的辅助功能权限；尚未请求或更改权限。")
    }
}

func attribute(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
    var value: CFTypeRef?
    guard AXUIElementCopyAttributeValue(element, name as CFString, &value) == .success else { return nil }
    return value
}

func text(_ element: AXUIElement, _ key: String) -> String {
    attribute(element, key) as? String ?? ""
}

func labels(_ element: AXUIElement) -> [String] {
    [kAXTitleAttribute, kAXDescriptionAttribute, kAXValueAttribute].map { text(element, $0) }.filter { !$0.isEmpty }
}

func enabled(_ element: AXUIElement) -> Bool {
    (attribute(element, kAXEnabledAttribute) as? Bool) == true
}

func elements(_ root: AXUIElement) -> [AXUIElement] {
    var found: [AXUIElement] = []
    var stack: [(AXUIElement, Int)] = [(root, 0)]
    while let (node, depth) = stack.popLast(), found.count < 2500 {
        found.append(node)
        guard depth < 15 else { continue }
        let children = attribute(node, kAXChildrenAttribute) as? [AXUIElement] ?? []
        stack.append(contentsOf: children.reversed().map { ($0, depth + 1) })
    }
    return found
}

func matches(_ node: AXUIElement, role: String, names: Set<String>) -> Bool {
    text(node, kAXRoleAttribute) == role && !Set(labels(node)).isDisjoint(with: names)
}

func findButton(_ nodes: [AXUIElement], names: Set<String>) -> AXUIElement? {
    nodes.first { matches($0, role: kAXButtonRole, names: names) }
}

func pause(_ seconds: TimeInterval) {
    RunLoop.current.run(until: Date().addingTimeInterval(seconds))
}

func parentClosed() -> Bool {
    var descriptor = pollfd(fd: STDIN_FILENO, events: Int16(POLLIN | POLLHUP), revents: 0)
    let result = poll(&descriptor, 1, 0)
    return result > 0 && (descriptor.revents & Int16(POLLIN | POLLHUP | POLLERR)) != 0
}

func openToolbox() throws -> NSRunningApplication {
    var result: NSRunningApplication?
    var finished = false
    let configuration = NSWorkspace.OpenConfiguration()
    configuration.activates = true
    NSWorkspace.shared.openApplication(at: toolboxURL, configuration: configuration) { app, _error in
        result = app
        finished = true
    }
    let deadline = Date().addingTimeInterval(8)
    while !finished && Date() < deadline { pause(0.05) }
    guard let app = result, app.bundleIdentifier == toolboxID,
          app.bundleURL?.standardizedFileURL == toolboxURL.standardizedFileURL else {
        throw HelperFailure(code: "helper_open_failed", message: "游戏助手未能打开，未执行辅助。")
    }
    return app
}

func selectHoYoPage(_ root: AXUIElement) throws {
    let deadline = Date().addingTimeInterval(6)
    while Date() < deadline {
        let nodes = elements(root)
        if nodes.contains(where: { text($0, kAXIdentifierAttribute) == "sidebar.hoYoAssistant" }) {
            for node in nodes where text(node, kAXIdentifierAttribute) == "sidebar.hoYoAssistant" {
                var candidate = node
                for _ in 0..<4 {
                    if text(candidate, kAXRoleAttribute) == kAXRowRole {
                        if AXUIElementSetAttributeValue(candidate, kAXSelectedAttribute as CFString, kCFBooleanTrue) == .success {
                            pause(0.15)
                            return
                        }
                    }
                    if AXUIElementPerformAction(candidate, kAXPressAction as CFString) == .success {
                        pause(0.15)
                        return
                    }
                    guard let parent = attribute(candidate, kAXParentAttribute),
                          CFGetTypeID(parent) == AXUIElementGetTypeID() else { break }
                    candidate = unsafeBitCast(parent, to: AXUIElement.self)
                }
            }
        }
        // Accessibility identifiers may be omitted by SwiftUI in some layouts.
        // Match a sidebar row with the exact observed product label only.
        for row in nodes where text(row, kAXRoleAttribute) == kAXRowRole {
            if elements(row).contains(where: { labels($0).contains("HoYoGames") }) {
                if AXUIElementSetAttributeValue(row, kAXSelectedAttribute as CFString, kCFBooleanTrue) == .success ||
                    AXUIElementPerformAction(row, kAXPressAction as CFString) == .success {
                    pause(0.15)
                    return
                }
            }
        }
        if let start = findButton(nodes, names: startLabels),
           nodes.contains(where: { labels($0).contains(where: { $0.hasPrefix("HoYoGames ") }) }),
           text(start, kAXRoleAttribute) == kAXButtonRole { return }
        pause(0.2)
    }
    throw HelperFailure(code: "helper_page_unavailable", message: "无法唯一定位游戏助手的 HoYoGames 页面，未执行辅助。")
}

func hasCountdown(_ nodes: [AXUIElement]) -> Bool {
    nodes.flatMap(labels).contains { value in
        value.range(of: #"^Launch the game; ([1-9]|1[0-9]|20) seconds remaining$"#, options: .regularExpression) != nil ||
        value.range(of: #"^请启动游戏，剩余 ([1-9]|1[0-9]|20) 秒$"#, options: .regularExpression) != nil
    }
}

func hasRestoreSuccess(_ nodes: [AXUIElement]) -> Bool {
    nodes.flatMap(labels).contains { value in
        value.range(of: #"^Updated [0-9]+ processes and restored hosts$"#, options: .regularExpression) != nil ||
        value.range(of: #"^已优化 [0-9]+ 个进程并恢复 hosts$"#, options: .regularExpression) != nil ||
        value == "Countdown complete; Wine process priority was unchanged and hosts were restored" ||
        value == "倒计时结束，未提升 Wine 进程优先级并已恢复 hosts"
    }
}

func hasRestoredCancellation(_ nodes: [AXUIElement]) -> Bool {
    nodes.flatMap(labels).contains { ["Cancelled and restored hosts", "已取消并恢复 hosts"].contains($0) }
}

func cancelOwned(_ root: AXUIElement) -> Bool {
    if let cancel = findButton(elements(root), names: cancelLabels), enabled(cancel) {
        guard AXUIElementPerformAction(cancel, kAXPressAction as CFString) == .success else { return false }
    }
    let deadline = Date().addingTimeInterval(5)
    while Date() < deadline {
        let nodes = elements(root)
        if hasRestoredCancellation(nodes) || hasRestoreSuccess(nodes) { return true }
        pause(0.15)
    }
    return false
}

func runHelper() throws {
    try preflight()
    let app = try openToolbox()
    let root = AXUIElementCreateApplication(app.processIdentifier)
    AXUIElementSetMessagingTimeout(root, 1)
    try selectHoYoPage(root)
    var nodes = elements(root)
    guard let start = findButton(nodes, names: startLabels), enabled(start),
          findButton(nodes, names: cancelLabels) == nil else {
        throw HelperFailure(code: "helper_already_running", message: "游戏助手已有流程或开始按钮不可用，本次没有接管或取消它。")
    }
    let waitControls = nodes.filter { text($0, kAXRoleAttribute) == kAXPopUpButtonRole &&
        labels($0).contains(where: { ["20 秒", "20 sec"].contains($0) }) }
    guard waitControls.count == 1 else {
        throw HelperFailure(code: "helper_wait_not_twenty", message: "游戏助手等待时间尚未确认为 20 秒，未修改设置或启动辅助。")
    }
    guard !parentClosed() else {
        throw HelperFailure(code: "startup_cancelled", message: "启动请求已结束，未执行辅助。")
    }
    guard AXUIElementPerformAction(start, kAXPressAction as CFString) == .success else {
        throw HelperFailure(code: "helper_press_failed", message: "游戏助手开始按钮未响应，未启动游戏。")
    }
    var completed = false
    defer {
        if !completed {
            let restored = cancelOwned(root)
            emit(restored ? "restored" : "error", code: restored ? nil : "helper_restore_unconfirmed",
                 message: restored ? "本次助手流程已取消并由原助手恢复。" : "无法确认原助手已恢复，请在 Mac 游戏工具箱检查本次状态。")
        }
    }
    let beginDeadline = Date().addingTimeInterval(10)
    var activeSeen = false
    while Date() < beginDeadline && !app.isTerminated {
        nodes = elements(root)
        if let currentStart = findButton(nodes, names: startLabels), !enabled(currentStart), hasCountdown(nodes) {
            activeSeen = true
            emit("ready", message: "本次游戏助手辅助已生效，可以启动游戏。")
            break
        }
        if parentClosed() { throw HelperFailure(code: "startup_cancelled", message: "启动请求已结束，正在由原助手恢复。") }
        pause(0.1)
    }
    guard activeSeen else {
        throw HelperFailure(code: "helper_begin_unconfirmed", message: "未看到本次助手倒计时，未启动游戏；正在由原助手恢复。")
    }
    let finishDeadline = Date().addingTimeInterval(30)
    while Date() < finishDeadline && !app.isTerminated {
        nodes = elements(root)
        if hasRestoreSuccess(nodes), let currentStart = findButton(nodes, names: startLabels), enabled(currentStart) {
            completed = true
            emit("restored", message: "本次游戏助手流程已完成并确认恢复。")
            return
        }
        if parentClosed() { throw HelperFailure(code: "startup_cancelled", message: "启动请求已结束，正在由原助手恢复。") }
        pause(0.15)
    }
    throw HelperFailure(code: "helper_finish_unconfirmed", message: "本次助手未按时确认完成，正在由原助手尝试取消与恢复。")
}

do {
    if CommandLine.arguments.dropFirst() == ["--preflight"] {
        try preflight()
        emit("ready", message: "游戏助手版本及现有辅助功能权限已确认。")
    } else if CommandLine.arguments.dropFirst() == ["--run"] {
        try runHelper()
    } else {
        throw HelperFailure(code: "invalid_arguments", message: "只接受 --preflight 或 --run。")
    }
} catch let error as HelperFailure {
    emit("error", code: error.code, message: error.message)
    exit(1)
} catch {
    emit("error", code: "helper_failed", message: "游戏助手自动操作未完成。")
    exit(1)
}
