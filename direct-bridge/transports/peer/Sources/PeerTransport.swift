import Foundation
import Network

public struct PeerCandidate {
    public let endpoint: NWEndpoint
    public let name: String
}

public final class PeerBrowser {
    public var onResults: (([PeerCandidate]) -> Void)?
    public var onState: ((String) -> Void)?
    private let queue = DispatchQueue(label: "stream.peer.discovery")
    private var browser: NWBrowser?

    public init() {}
    public func start() {
        queue.async { [self] in
            guard browser == nil else { return }
            let parameters = NWParameters.tcp
            parameters.includePeerToPeer = true
            let browser = NWBrowser(for: .bonjour(type: PeerProtocol.serviceType, domain: nil), using: parameters)
            self.browser = browser
            browser.stateUpdateHandler = { [weak self] state in
                switch state {
                case .ready: self?.onState?("正在查找附近主机（允许点对点）")
                case .failed: self?.onState?("附近主机发现失败")
                case .waiting: self?.onState?("正在等待附近主机发现可用")
                default: break
                }
            }
            browser.browseResultsChangedHandler = { [weak self] results, _ in
                let candidates = results.compactMap { result -> PeerCandidate? in
                    guard case let .service(name, _, _, _) = result.endpoint else { return nil }
                    return PeerCandidate(endpoint: result.endpoint, name: name)
                }.sorted { $0.name < $1.name }
                self?.onResults?(candidates)
            }
            browser.start(queue: queue)
        }
    }
    public func stop() {
        queue.async { [self] in browser?.cancel(); browser = nil; onResults?([]) }
    }
}

/// One independently authenticated TLS connection per local HTTP connection.
/// The URL is local to the iPhone; retain this object for the session lifetime.
public final class PeerLoopbackProxy {
    public var onReady: ((URL) -> Void)?
    public var onState: ((String) -> Void)?
    public var onDisconnect: ((String) -> Void)?
    public var onPath: ((PeerPathEvidence) -> Void)?
    private let queue = DispatchQueue(label: "stream.peer.client", qos: .userInitiated)
    private let endpoint: NWEndpoint
    private let token: String
    private var listener: NWListener?
    private var pairs: [UUID: PeerPipe] = [:]

    public init(endpoint: NWEndpoint, token: String) throws {
        try PeerProtocol.validateToken(token)
        self.endpoint = endpoint; self.token = token
    }

    public func start() {
        queue.async { [self] in
            guard listener == nil else { return }
            do {
                let listener = try NWListener(using: PeerProtocol.tcpParameters(loopbackPort: 0), on: .any)
                self.listener = listener
                listener.stateUpdateHandler = { [weak self, weak listener] state in
                    guard let self else { return }
                    switch state {
                    case .ready:
                        guard let port = listener?.port else { return }
                        self.onState?("附近通道已准备，等待会话认证")
                        self.onReady?(URL(string: "http://127.0.0.1:\(port.rawValue)")!)
                    case .failed: self.onDisconnect?("附近通道本地入口失败"); self.stopOnQueue()
                    default: break
                    }
                }
                listener.newConnectionHandler = { [weak self] incoming in self?.accept(incoming) }
                listener.start(queue: queue)
            } catch { onDisconnect?("无法创建附近通道") }
        }
    }

    private func accept(_ incoming: NWConnection) {
        guard pairs.count < PeerProtocol.connectionLimit else { incoming.cancel(); return }
        let id = UUID()
        let pipe = PeerPipe(left: incoming, makeRight: { [endpoint, token] in
            NWConnection(to: endpoint, using: try PeerProtocol.secureParameters(token: token))
        }, queue: queue, observeLeft: false)
        pairs[id] = pipe
        pipe.onPath = { [weak self] in self?.onPath?($0) }
        pipe.onReady = { [weak self] in self?.onState?("附近通道已认证（实际路径见诊断）") }
        pipe.onClosed = { [weak self] failed in
            self?.pairs.removeValue(forKey: id)
            if failed { self?.onState?("附近通道连接失败或中断") }
            // URLSession owns HTTP/session failure recovery. A single pooled socket
            // closing is not a reason to tear down every other socket or the lease.
        }
        pipe.start()
    }

    public func stop() { queue.async { [self] in stopOnQueue() } }
    private func stopOnQueue() {
        listener?.cancel(); listener = nil
        let old = Array(pairs.values); pairs.removeAll()
        old.forEach { $0.close(failed: false) }
    }
}

/// The upstream is a fixed, locally configured current-session endpoint. A remote
/// peer cannot select a destination. TLS authentication precedes opening upstream.
public final class PeerHostGateway {
    public var onReady: ((UInt16, String) -> Void)?
    public var onState: ((String) -> Void)?
    public var onFailure: ((String) -> Void)?
    public var onPath: ((PeerPathEvidence) -> Void)?
    private let queue = DispatchQueue(label: "stream.peer.gateway", qos: .userInitiated)
    private let host: String
    private let port: UInt16
    private let token: String
    public let serviceName: String
    private let lifetime: TimeInterval?
    private var listener: NWListener?
    private var pairs: [UUID: PeerPipe] = [:]
    private var expiry: DispatchWorkItem?

    public init(upstreamHost: String, upstreamPort: UInt16, token: String,
                serviceName: String = "Genshin-" + UUID().uuidString.prefix(8),
                lifetime: TimeInterval? = nil) throws {
        try PeerProtocol.validateToken(token)
        let octets = upstreamHost.split(separator: ".", omittingEmptySubsequences: false).compactMap { Int(String($0)) }
        guard upstreamPort > 0, octets.count == 4, octets.allSatisfy({ (0...255).contains($0) }),
              octets.map(String.init).joined(separator: ".") == upstreamHost,
              octets[0] == 127 || octets[0] == 10 || (octets[0] == 172 && (16...31).contains(octets[1])) ||
                (octets[0] == 192 && octets[1] == 168) || (octets[0] == 169 && octets[1] == 254),
              lifetime.map({ $0.isFinite && (1...3600).contains($0) }) ?? true, !serviceName.isEmpty,
              serviceName.utf8.count <= 63, !serviceName.contains(token) else { throw PeerError.invalidConfiguration }
        host = upstreamHost; port = upstreamPort; self.token = token
        self.serviceName = serviceName; self.lifetime = lifetime
    }

    public func start() {
        queue.async { [self] in
            guard listener == nil else { return }
            do {
                let listener = try NWListener(using: PeerProtocol.secureParameters(token: token), on: .any)
                self.listener = listener
                listener.service = NWListener.Service(name: serviceName, type: PeerProtocol.serviceType)
                listener.stateUpdateHandler = { [weak self, weak listener] state in
                    guard let self else { return }
                    switch state {
                    case .ready:
                        if let port = listener?.port { self.onReady?(port.rawValue, self.serviceName) }
                        self.onState?("附近主机已发布（允许点对点）")
                    case .failed:
                        self.onState?("附近主机监听失败"); self.stopOnQueue(); self.onFailure?("listener_failed")
                    default: break
                    }
                }
                listener.newConnectionHandler = { [weak self] incoming in self?.accept(incoming) }
                listener.start(queue: queue)
                if let lifetime {
                    let expiry = DispatchWorkItem { [weak self] in
                        self?.onState?("附近通道已到期"); self?.stopOnQueue(); self?.onFailure?("lifetime_expired")
                    }
                    self.expiry = expiry
                    queue.asyncAfter(deadline: .now() + lifetime, execute: expiry)
                }
            } catch { onState?("无法创建附近主机"); onFailure?("listener_creation_failed") }
        }
    }

    private func accept(_ incoming: NWConnection) {
        guard pairs.count < PeerProtocol.connectionLimit else { incoming.cancel(); return }
        let id = UUID()
        var rewriter = PeerHTTPRewriter(upstreamHost: host, upstreamPort: port, token: token)
        let pipe = PeerPipe(left: incoming, makeRight: { [host, port] in
            NWConnection(host: NWEndpoint.Host(host), port: NWEndpoint.Port(rawValue: port)!,
                         using: PeerProtocol.tcpParameters())
        }, queue: queue, observeLeft: true, transform: { try rewriter.append($0) },
           hasPartialRequest: { rewriter.hasPartialRequest })
        pairs[id] = pipe
        pipe.onPath = { [weak self] in self?.onPath?($0) }
        pipe.onClosed = { [weak self] _ in self?.pairs.removeValue(forKey: id) }
        pipe.start()
    }
    public func stop() { queue.async { [self] in stopOnQueue() } }
    private func stopOnQueue() {
        expiry?.cancel(); expiry = nil
        listener?.cancel(); listener = nil
        let old = Array(pairs.values); pairs.removeAll()
        old.forEach { $0.close(failed: false) }
    }
}

/// Bounded backpressure: at most one <=64 KiB receive/send per direction. A media
/// stream never shares the same TCP connection as a separate control request.
private final class PeerPipe {
    var onReady: (() -> Void)?
    var onPath: ((PeerPathEvidence) -> Void)?
    var onClosed: ((Bool) -> Void)?
    private let left: NWConnection
    private var right: NWConnection?
    private let makeRight: () throws -> NWConnection
    private let queue: DispatchQueue
    private let observeLeft: Bool
    private let transform: ((Data) throws -> Data)?
    private let hasPartialRequest: (() -> Bool)?
    private var timeout: DispatchWorkItem?
    private var closed = false
    private var ended: Set<Int> = []

    init(left: NWConnection, makeRight: @escaping () throws -> NWConnection, queue: DispatchQueue,
         observeLeft: Bool, transform: ((Data) throws -> Data)? = nil, hasPartialRequest: (() -> Bool)? = nil) {
        self.left = left; self.makeRight = makeRight; self.queue = queue
        self.observeLeft = observeLeft; self.transform = transform; self.hasPartialRequest = hasPartialRequest
    }

    func start() {
        if observeLeft { observe(left) }
        left.stateUpdateHandler = { [weak self] state in
            guard let self, !self.closed else { return }
            switch state {
            case .ready: self.startRight()
            case .failed, .cancelled: self.close(failed: true)
            default: break
            }
        }
        let timeout = DispatchWorkItem { [weak self] in self?.close(failed: true) }
        self.timeout = timeout
        queue.asyncAfter(deadline: .now() + PeerProtocol.handshakeTimeout, execute: timeout)
        left.start(queue: queue)
    }

    private func observe(_ connection: NWConnection) {
        connection.pathUpdateHandler = { [weak self] path in self?.onPath?(PeerPathEvidence(path)) }
    }

    private func startRight() {
        guard right == nil else { return }
        do {
            let right = try makeRight(); self.right = right
            if !observeLeft { observe(right) }
            right.stateUpdateHandler = { [weak self, weak right] state in
                guard let self, let right, !self.closed else { return }
                switch state {
                case .ready:
                    self.timeout?.cancel(); self.timeout = nil
                    let observed = self.observeLeft ? self.left : right
                    if let path = observed.currentPath { self.onPath?(PeerPathEvidence(path)) }
                    self.onReady?()
                    self.pump(self.left, to: right, direction: 0)
                    self.pump(right, to: self.left, direction: 1)
                case .failed, .cancelled: self.close(failed: true)
                default: break
                }
            }
            right.start(queue: queue)
        } catch { close(failed: true) }
    }

    private func pump(_ source: NWConnection, to destination: NWConnection, direction: Int) {
        guard !closed else { return }
        source.receive(minimumIncompleteLength: 1, maximumLength: 65_536) { [weak self] data, _, complete, error in
            guard let self, !self.closed else { return }
            guard error == nil else { self.close(failed: true); return }
            do {
                let raw = data ?? Data()
                let payload = direction == 0 ? try self.transform?(raw) ?? raw : raw
                if complete && direction == 0 && self.hasPartialRequest?() == true {
                    self.close(failed: true); return
                }
                if payload.isEmpty && !complete { self.pump(source, to: destination, direction: direction); return }
                destination.send(content: payload.isEmpty ? nil : payload,
                                 contentContext: complete ? .finalMessage : .defaultMessage,
                                 isComplete: true, completion: .contentProcessed { [weak self] error in
                    guard let self, !self.closed else { return }
                    guard error == nil else { self.close(failed: true); return }
                    if complete {
                        self.ended.insert(direction)
                        // HTTP response EOF is terminal after its bytes have been
                        // forwarded. TLS can leave the opposite receive pending;
                        // waiting for both EOFs leaked closed status-request slots.
                        // A live media stream has no response EOF and stays open.
                        if direction == 1 || self.ended.count == 2 { self.close(failed: false) }
                    } else { self.pump(source, to: destination, direction: direction) }
                })
            } catch { self.close(failed: true) }
        }
    }

    func close(failed: Bool) {
        guard !closed else { return }
        closed = true; timeout?.cancel(); timeout = nil
        left.cancel(); right?.cancel()
        onClosed?(failed); onClosed = nil
    }
}
