import Foundation

/// Owns only the selected path. SessionController retains authentication,
/// controller leases and touch recovery for every transport.
final class TransportCoordinator {
    enum Route: Int {
        case lan, nearby, usb
        var title: String {
            switch self {
            case .lan: return "局域网"
            case .nearby: return "附近连接"
            case .usb: return "USB"
            }
        }
        var hint: String {
            switch self {
            case .lan: return "iPhone 与 Mac 连接同一局域网。首次连接请允许访问本地网络。"
            case .nearby: return "保持 Wi-Fi 与蓝牙开启。允许点对点连接，实际路径由系统选择。"
            case .usb: return "用数据线连接 Mac，解锁并信任此电脑。Mac 主机需要开启 USB 通道。"
            }
        }
    }
    var onState: ((String) -> Void)?
    var onReady: ((Connection) -> Void)?
    var onFailure: ((String) -> Void)?
    var onCandidates: (([String]) -> Void)?
    private var epoch = UUID()
    private var browser: PeerBrowser?
    private var proxy: PeerLoopbackProxy?
    private var usb: USBTransport?
    private var candidates: [PeerCandidate] = []
    private var original: Connection?
    private var deadline: DispatchWorkItem?
    private var selecting = false
    private var delivered = false

    func start(_ route: Route, connection: Connection) {
        dispatchPrecondition(condition: .onQueue(.main))
        stop()
        original = connection
        let current = epoch
        if route == .lan { deliver(connection.baseURL, current: current); return }
        let timeout = DispatchWorkItem { [weak self] in
            guard let self, self.epoch == current, !self.delivered else { return }
            self.fail(route == .usb ? "未连接 USB 通道。请确认数据线、信任状态和 Mac 主机。" : "未找到可用的附近主机。请确认 Mac 已开启附近通道。", current: current)
        }
        deadline = timeout
        DispatchQueue.main.asyncAfter(deadline: .now() + (route == .usb ? 30 : 20), execute: timeout)
        if route == .usb {
            let transport = USBTransport()
            usb = transport
            transport.onState = { [weak self] message in self?.dispatch(current) { $0.onState?(message) } }
            transport.onReady = { [weak self] url in self?.dispatch(current) { $0.deliver(url, current: current) } }
            transport.onDisconnect = { [weak self] in self?.dispatch(current) { $0.fail("USB 连接已中断，触点已释放。", current: current) } }
            do { try transport.start(token: connection.token) }
            catch { fail(error.localizedDescription, current: current) }
        } else {
            let browser = PeerBrowser()
            self.browser = browser
            browser.onState = { [weak self] message in self?.dispatch(current) { $0.onState?(message) } }
            browser.onResults = { [weak self] values in
                self?.dispatch(current) { owner in
                    guard !owner.selecting, !values.isEmpty, owner.proxy == nil else { return }
                    owner.candidates = values
                    if values.count == 1 { owner.selectPeer(at: 0) }
                    else { owner.selecting = true; owner.onCandidates?(values.map(\.name)) }
                }
            }
            browser.start()
        }
    }

    func selectPeer(at index: Int) {
        guard proxy == nil, candidates.indices.contains(index), let original else { return }
        let current = epoch, candidate = candidates[index]
        browser?.stop(); browser = nil
        candidates.removeAll(); selecting = false
        do {
            let proxy = try PeerLoopbackProxy(endpoint: candidate.endpoint, token: original.token)
            self.proxy = proxy
            proxy.onState = { [weak self] message in self?.dispatch(current) { $0.onState?(message) } }
            proxy.onReady = { [weak self] url in self?.dispatch(current) { $0.deliver(url, current: current) } }
            proxy.onDisconnect = { [weak self] message in self?.dispatch(current) { $0.fail(message, current: current) } }
            proxy.onPath = { [weak self] evidence in self?.dispatch(current) { $0.recordPath(evidence) } }
            proxy.start()
        } catch { fail(error.localizedDescription, current: current) }
    }

    func stop() {
        epoch = UUID()
        deadline?.cancel(); deadline = nil
        browser?.stop(); browser = nil
        proxy?.stop(); proxy = nil
        usb?.stop(); usb = nil
        candidates.removeAll(); original = nil; selecting = false; delivered = false
    }

    private func dispatch(_ current: UUID, _ action: @escaping (TransportCoordinator) -> Void) {
        DispatchQueue.main.async { [weak self] in
            guard let self, self.epoch == current else { return }
            action(self)
        }
    }
    private func deliver(_ url: URL, current: UUID) {
        guard epoch == current, !delivered, let original else { return }
        do {
            var components = URLComponents(url: url, resolvingAgainstBaseURL: false)!
            components.fragment = "token=" + original.token
            let connection = try Connection(text: components.string ?? "")
            delivered = true; deadline?.cancel(); deadline = nil
            onReady?(connection)
        } catch { fail(error.localizedDescription, current: current) }
    }
    private func fail(_ message: String, current: UUID) {
        guard epoch == current else { return }
        stop()
        onFailure?(message)
    }
    private func recordPath(_ evidence: PeerPathEvidence) {
        // NWPath's available interfaces do not prove which Wi-Fi link carries
        // data. Preserve the component's explicit unverified-P2P flag.
        guard let directory = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first,
              let data = try? JSONEncoder().encode(evidence) else { return }
        let url = directory.appendingPathComponent("NearbyTransportPath.json")
        try? data.write(to: url, options: .atomic)
        try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
    }
}
