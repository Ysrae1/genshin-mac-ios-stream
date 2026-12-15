import Foundation
import Network
import CryptoKit

/// Foreground-only reverse USB bridge. The original device and HTTP listeners
/// remain on loopback. A separate IPv6 device listener admits only authenticated
/// same-/64 CoreDevice-shaped endpoint pairs; it never exposes the HTTP listener.
/// One local HTTP connection consumes one authenticated USB connection.
final class USBTransport {
    var onReady: ((URL) -> Void)?
    var onState: ((String) -> Void)?
    var onDisconnect: (() -> Void)?
    private(set) var localURL: URL?
    private let queue = DispatchQueue(label: "stream.usb.transport", qos: .userInteractive)
    private var deviceListener: NWListener?
    private var tunnelListener: NWListener?
    private var localListener: NWListener?
    private var token = ""
    private var generation = UUID()
    private var idle: [NWConnection] = []
    private var pending: [NWConnection] = []
    private var authenticating: [ObjectIdentifier: NWConnection] = [:]
    private var pipes: [UUID: USBPipe] = [:]
    private var readyReported = false
    private var stopping = true
    private var receiveTrace: USBReceiveTraceRecorder?
    private var traceIdleArms: [ObjectIdentifier: Double] = [:]
    private var traceGeneration: UInt64 = 0

    enum Failure: Error, LocalizedError {
        case invalidToken
        var errorDescription: String? { "USB 会话令牌无效，请重新配对。" }
    }

    func start(token: String, devicePort: UInt16 = 49372) throws {
        guard (16...256).contains(token.utf8.count), token.utf8.allSatisfy({
            (48...57).contains($0) || (65...90).contains($0) || (97...122).contains($0) || $0 == 45 || $0 == 95
        }) else { throw Failure.invalidToken }
        let remote = try NWListener(using: Self.parameters(port: devicePort))
        let local = try NWListener(using: Self.parameters(port: 0))
        let tunnelParameters = Self.parameters(port: 49373)
        tunnelParameters.requiredLocalEndpoint = .hostPort(host: .ipv6(.any), port: 49373)
        (tunnelParameters.defaultProtocolStack.internetProtocol as? NWProtocolIP.Options)?.version = .v6
        // An unavailable optional tunnel port must not disable the original USB path.
        let tunnel = try? NWListener(using: tunnelParameters)
        queue.async { [weak self] in
            guard let self else { return }
            self.stopOnQueue()
            self.stopping = false; self.token = token
            if USBReceiveTraceRecorder.enabled || USBQueueProbe.enabled {
                self.traceGeneration += 1
                self.receiveTrace = USBReceiveTraceRecorder(queue: self.queue, generation: self.traceGeneration)
            }
            self.deviceListener = remote; self.localListener = local; self.tunnelListener = tunnel
            let current = self.generation
            remote.newConnectionHandler = { [weak self] in self?.acceptUSB($0, current: current) }
            tunnel?.newConnectionHandler = { [weak self] in
                self?.acceptUSB($0, current: current, requireTunnelEndpoints: true)
            }
            local.newConnectionHandler = { [weak self] in self?.acceptLocal($0, current: current) }
            remote.stateUpdateHandler = { [weak self] state in
                guard let self, current == self.generation else { return }
                if case .failed = state { self.failed("USB 监听失败") }
            }
            local.stateUpdateHandler = { [weak self] state in
                guard let self, current == self.generation else { return }
                switch state {
                case .ready:
                    guard let port = local.port else { return }
                    self.localURL = URL(string: "http://127.0.0.1:\(port.rawValue)")
                    self.reportReady()
                case .failed: self.failed("USB 本机通道不可用")
                default: break
                }
            }
            remote.start(queue: self.queue); local.start(queue: self.queue)
            tunnel?.start(queue: self.queue)
            self.state("USB 等待 Mac 连接")
        }
    }

    // Callers may immediately drop their last reference after stop(). Retain the
    // transport until its serialized cleanup has actually run.
    func stop() { queue.async { self.stopOnQueue() } }

    private static func parameters(port: UInt16) -> NWParameters {
        let tcp = NWProtocolTCP.Options()
        tcp.noDelay = true
        tcp.enableKeepalive = true
        tcp.keepaliveIdle = 2; tcp.keepaliveInterval = 1; tcp.keepaliveCount = 3
        let parameters = NWParameters(tls: nil, tcp: tcp)
        parameters.requiredLocalEndpoint = .hostPort(host: "127.0.0.1", port: NWEndpoint.Port(rawValue: port)!)
        parameters.allowLocalEndpointReuse = true
        return parameters
    }

    // Address shape is an admission filter, not proof of USB. The Mac additionally
    // validates the live wired assertion/interface and binds its socket to it.
    static func acceptsTunnelEndpoints(local: NWEndpoint?, remote: NWEndpoint?) -> Bool {
        guard case .hostPort(let localHost, let localPort) = local,
              case .hostPort(let remoteHost, _) = remote,
              localPort.rawValue == 49373,
              case .ipv6(let localIP) = localHost,
              case .ipv6(let remoteIP) = remoteHost else { return false }
        let a = Array(localIP.rawValue), b = Array(remoteIP.rawValue)
        guard a.count == 16, b.count == 16,
              a[0] & 0xfe == 0xfc, b[0] & 0xfe == 0xfc,
              a.prefix(8) == b.prefix(8),
              a[8..<15].allSatisfy({ $0 == 0 }), b[8..<15].allSatisfy({ $0 == 0 }) else { return false }
        return a[15] == 1 && b[15] == 2
    }

    private func acceptUSB(_ connection: NWConnection, current: UUID, requireTunnelEndpoints: Bool = false) {
        guard current == generation, !stopping,
              authenticating.count + idle.count + pipes.count < 12 else { connection.cancel(); return }
        let identity = ObjectIdentifier(connection)
        authenticating[identity] = connection
        connection.stateUpdateHandler = { [weak self, weak connection] state in
            guard let self, let connection, self.generation == current else { return }
            switch state {
            case .ready:
                if requireTunnelEndpoints && !Self.acceptsTunnelEndpoints(
                    local: connection.currentPath?.localEndpoint,
                    remote: connection.currentPath?.remoteEndpoint) {
                    self.authenticating.removeValue(forKey: identity); connection.cancel(); return
                }
                self.challenge(connection, current: current)
            case .failed, .cancelled: self.removeIdle(connection, current: current)
            default: break
            }
        }
        connection.start(queue: queue)
        queue.asyncAfter(deadline: .now() + 4) { [weak self, weak connection] in
            guard let self, let connection, current == self.generation,
                  self.authenticating[identity] != nil else { return }
            self.authenticating.removeValue(forKey: identity); connection.cancel()
        }
    }

    private func challenge(_ connection: NWConnection, current: UUID) {
        let nonce = Data((0..<32).map { _ in UInt8.random(in: 0...255) })
        let hex = nonce.map { String(format: "%02x", $0) }.joined()
        let key = SymmetricKey(data: Data(token.utf8))
        let proof = HMAC<SHA256>.authenticationCode(for: Data("GSUSB1:".utf8) + nonce, using: key)
        let expected = Data(("AUTH " + proof.map { String(format: "%02x", $0) }.joined() + "\n").utf8)
        connection.send(content: Data("GSUSB1 \(hex)\n".utf8), completion: .contentProcessed { [weak self, weak connection] error in
            guard let self, let connection, current == self.generation else { return }
            guard error == nil else { connection.cancel(); return }
            self.readAuth(connection, expected: expected, current: current)
        })
    }

    private func readAuth(_ connection: NWConnection, expected: Data, current: UUID) {
        connection.receive(minimumIncompleteLength: expected.count, maximumLength: expected.count) { [weak self, weak connection] data, _, complete, error in
            guard let self, let connection, current == self.generation else { return }
            guard error == nil, !complete, let data, Self.constantTimeEqual(data, expected) else {
                self.authenticating.removeValue(forKey: ObjectIdentifier(connection)); connection.cancel(); return
            }
            connection.send(content: Data("OK\n".utf8), completion: .contentProcessed { [weak self, weak connection] error in
                guard let self, let connection, current == self.generation else { return }
                self.authenticating.removeValue(forKey: ObjectIdentifier(connection))
                guard error == nil else { connection.cancel(); return }
                self.idle.append(connection)
                self.watchIdle(connection, current: current)
                self.reportReady(); self.pair()
            })
        }
    }

    // Keep a receive outstanding even for idle slots: unplug/EOF must not leave
    // apparently ready sockets in the pool. Once assigned, transfer that first
    // receive to the pipe instead of starting a concurrent receive.
    private func watchIdle(_ connection: NWConnection, current: UUID) {
        if receiveTrace != nil {
            traceIdleArms[ObjectIdentifier(connection)] = ProcessInfo.processInfo.systemUptime
        }
        connection.receive(minimumIncompleteLength: 1, maximumLength: 65536) { [weak self, weak connection] data, _, complete, error in
            let callbackAt = self?.receiveTrace != nil ? ProcessInfo.processInfo.systemUptime : nil
            guard let self, let connection, current == self.generation else { return }
            if let pipe = self.pipes.values.first(where: { $0.remote === connection }) {
                pipe.firstRemoteReceive(data: data, complete: complete, error: error, callbackAt: callbackAt)
            } else {
                self.removeIdle(connection, current: current)
                connection.cancel()
            }
        }
    }

    private static func constantTimeEqual(_ lhs: Data, _ rhs: Data) -> Bool {
        guard lhs.count == rhs.count else { return false }
        var difference: UInt8 = 0
        for (a, b) in zip(lhs, rhs) { difference |= a ^ b }
        return difference == 0
    }

    private func acceptLocal(_ connection: NWConnection, current: UUID) {
        guard current == generation, !stopping, pending.count < 8, readyReported else { connection.cancel(); return }
        pending.append(connection)
        connection.start(queue: queue)
        pair()
        queue.asyncAfter(deadline: .now() + 3) { [weak self, weak connection] in
            guard let self, let connection, current == self.generation,
                  let index = self.pending.firstIndex(where: { $0 === connection }) else { return }
            self.pending.remove(at: index); connection.cancel()
        }
    }

    private func pair() {
        while !idle.isEmpty && !pending.isEmpty {
            let local = pending.removeFirst(), remote = idle.removeFirst()
            let id = UUID(), current = generation
            let armedAt = traceIdleArms.removeValue(forKey: ObjectIdentifier(remote))
            let pipe = USBPipe(local: local, remote: remote, traceRecorder: receiveTrace,
                               firstRemoteArm: armedAt) { [weak self] failed in
                guard let self, current == self.generation else { return }
                self.pipes.removeValue(forKey: id)
                // Any failed active tunnel invalidates the controller lease locally.
                // Existing host watchdog and native stream close release remotely.
                if failed { self.failed("USB 连接已中断") }
            }
            pipes[id] = pipe
            pipe.start()
        }
    }

    private func removeIdle(_ connection: NWConnection, current: UUID) {
        traceIdleArms.removeValue(forKey: ObjectIdentifier(connection))
        authenticating.removeValue(forKey: ObjectIdentifier(connection))
        idle.removeAll { $0 === connection }
        guard readyReported, !stopping else { return }
        queue.asyncAfter(deadline: .now() + 1) { [weak self] in
            guard let self, current == self.generation, self.readyReported,
                  self.idle.isEmpty, self.pipes.isEmpty else { return }
            self.failed("USB 连接已断开")
        }
    }

    private func reportReady() {
        guard !readyReported, idle.count >= 2, let url = localURL else { return }
        readyReported = true
        state("USB 数据通道已连接")
        DispatchQueue.main.async { [weak self] in self?.onReady?(url) }
    }

    private func state(_ message: String) {
        DispatchQueue.main.async { [weak self] in self?.onState?(message) }
    }

    private func failed(_ message: String) {
        guard !stopping else { return }
        stopOnQueue(); state(message)
        DispatchQueue.main.async { [weak self] in self?.onDisconnect?() }
    }

    private func stopOnQueue() {
        stopping = true; generation = UUID(); readyReported = false; localURL = nil; token = ""
        deviceListener?.cancel(); deviceListener = nil
        tunnelListener?.cancel(); tunnelListener = nil
        localListener?.cancel(); localListener = nil
        for connection in idle + pending + Array(authenticating.values) { connection.cancel() }
        idle.removeAll(); pending.removeAll(); authenticating.removeAll()
        // Detach the collection before cancellation. cancel() marks each pipe
        // finished and does not invoke completion; any queued callback is also
        // invalidated by the generation change above.
        let closingPipes = Array(pipes.values)
        pipes.removeAll()
        for pipe in closingPipes { pipe.cancel() }
        traceIdleArms.removeAll()
        receiveTrace?.finish(); receiveTrace = nil
    }
}

private final class USBPipe {
    let local: NWConnection
    let remote: NWConnection
    let completion: (Bool) -> Void
    private var finished = false
    private let traceRecorder: USBReceiveTraceRecorder?
    private let firstRemoteArm: Double?
    private var requestProbe = USBMediaRequestProbe()
    private var receiveTrace: USBReceiveTraceState?
    init(local: NWConnection, remote: NWConnection, traceRecorder: USBReceiveTraceRecorder?,
         firstRemoteArm: Double?, completion: @escaping (Bool) -> Void) {
        self.local = local; self.remote = remote; self.completion = completion
        self.traceRecorder = traceRecorder; self.firstRemoteArm = firstRemoteArm
    }
    func start() {
        for connection in [local, remote] {
            connection.stateUpdateHandler = { [weak self] state in
                if case .failed = state { self?.finish(failed: true) }
            }
        }
        pump(from: local, to: remote)
        // The remote already has exactly one receive armed by watchIdle.
    }
    func firstRemoteReceive(data: Data?, complete: Bool, error: NWError?, callbackAt: Double?) {
        received(data: data, complete: complete, error: error, from: remote, to: local, callbackAt: callbackAt)
    }
    func cancel() {
        receiveTrace?.end(reason: 1, at: ProcessInfo.processInfo.systemUptime)
        finished = true; local.cancel(); remote.cancel()
    }
    private func finish(failed: Bool) {
        guard !finished else { return }
        receiveTrace?.end(reason: failed ? 3 : 2, at: ProcessInfo.processInfo.systemUptime)
        finished = true; local.cancel(); remote.cancel(); completion(failed)
    }
    private func end(_ destination: NWConnection) {
        destination.send(content: nil, contentContext: .finalMessage, isComplete: true,
                         completion: .contentProcessed { [weak self] error in
            self?.finish(failed: error != nil)
        })
    }
    private func pump(from source: NWConnection, to destination: NWConnection) {
        guard !finished else { return }
        if source === remote { receiveTrace?.arm(at: ProcessInfo.processInfo.systemUptime) }
        source.receive(minimumIncompleteLength: 1, maximumLength: 65536) { [weak self] data, _, complete, error in
            let callbackAt = self?.receiveTrace != nil && source === self?.remote ? ProcessInfo.processInfo.systemUptime : nil
            self?.received(data: data, complete: complete, error: error, from: source, to: destination, callbackAt: callbackAt)
        }
    }
    private func received(data: Data?, complete: Bool, error: NWError?, from source: NWConnection, to destination: NWConnection,
                          callbackAt: Double? = nil) {
        guard !finished else { return }
        if source === local, let traceRecorder, let data, requestProbe.consume(data) {
            let trace = traceRecorder.beginMedia(at: ProcessInfo.processInfo.systemUptime)
            receiveTrace = trace
            if let firstRemoteArm { trace.arm(at: firstRemoteArm, includesIdle: true) }
        }
        if source === remote, let receiveTrace {
            receiveTrace.received(bytes: data?.count ?? 0, at: callbackAt ?? ProcessInfo.processInfo.systemUptime,
                                  complete: complete, error: error != nil)
            if let data { receiveTrace.inspectHeader(data) }
        }
        guard error == nil else { finish(failed: true); return }
        if let data, !data.isEmpty {
            if source === remote { receiveTrace?.sendStarted(at: ProcessInfo.processInfo.systemUptime) }
            destination.send(content: data, completion: .contentProcessed { [weak self] error in
                let completedAt = self?.receiveTrace != nil && source === self?.remote ? ProcessInfo.processInfo.systemUptime : nil
                guard let self, !self.finished else { return }
                if let completedAt { self.receiveTrace?.sendProcessed(at: completedAt, error: error != nil) }
                if error != nil { self.finish(failed: true) }
                else if complete { self.end(destination) }
                else { self.pump(from: source, to: destination) }
            })
        } else {
            if source === remote { receiveTrace?.completeWithoutSend() }
            if complete { end(destination) }
            else { pump(from: source, to: destination) }
        }
    }
}

// Optional numeric diagnostics only. No request, response, endpoint or credential
// bytes are retained. The fixed-prefix recognizer stops before any query/header.
private struct USBMediaRequestProbe {
    private static let prefix = Array("GET /native/stream".utf8)
    private var matched = 0
    private var finished = false
    mutating func consume(_ data: Data) -> Bool {
        guard !finished else { return false }
        for byte in data {
            if matched == Self.prefix.count {
                finished = true
                return byte == 32 || byte == 63
            }
            guard byte == Self.prefix[matched] else { finished = true; return false }
            matched += 1
        }
        return false
    }
}

private struct USBReceiveTraceCycle: Encodable {
    // Half-open offsets cover raw HTTP response bytes, headers/framing included,
    // from zero AFTER GSUSB authentication. They are not media payload offsets.
    var sequence: UInt64
    var response_offset_start: UInt64
    var response_offset_end: UInt64
    var receive_armed_uptime_s: Double?
    var receive_callback_uptime_s: Double
    var previous_receive_callback_uptime_s: Double?
    var previous_send_processed_uptime_s: Double?
    var receive_arm_includes_idle: Int
    var receive_complete: Int
    var receive_error: Int
    var send_started_uptime_s: Double?
    var send_processed_uptime_s: Double?
    var send_error: Int?
    var anomaly_mask: Int = 0

    mutating func classify() {
        anomaly_mask = 0
        // The idle receive is armed before assignment; its wait is not a stall.
        if receive_arm_includes_idle == 0, let armed = receive_armed_uptime_s,
           receive_callback_uptime_s - armed >= 0.05 { anomaly_mask |= 1 }
        if let previous = previous_receive_callback_uptime_s,
           receive_callback_uptime_s - previous >= 0.05 { anomaly_mask |= 2 }
        if let start = send_started_uptime_s, let end = send_processed_uptime_s,
           end - start >= 0.05 { anomaly_mask |= 4 }
        if let start = send_started_uptime_s, start - receive_callback_uptime_s >= 0.05 { anomaly_mask |= 8 }
        if let previous = previous_send_processed_uptime_s, let arm = receive_armed_uptime_s,
           arm - previous >= 0.05 { anomaly_mask |= 16 }
    }
}

private struct USBReceiveTraceRing {
    let capacity: Int
    private(set) var total: UInt64 = 0
    private var entries: [USBReceiveTraceCycle] = []
    mutating func append(_ cycle: USBReceiveTraceCycle) {
        if entries.count < capacity { entries.append(cycle) }
        else { entries[Int(total % UInt64(capacity))] = cycle }
        total += 1
    }
    func ordered() -> [USBReceiveTraceCycle] {
        guard entries.count == capacity else { return entries }
        let index = Int(total % UInt64(capacity))
        return Array(entries[index...]) + entries[..<index]
    }
}

private struct USBReceiveTraceMediaSnapshot: Encodable {
    var media_generation: UInt64
    var media_started_uptime_s: Double
    var ended_uptime_s: Double?
    var end_reason: Int
    var response_offset_first: UInt64 = 0
    var response_offset_end: UInt64
    var response_header_bytes: UInt64?
    var body_first_offset: UInt64?
    var receive_calls: UInt64
    var receive_callbacks: UInt64
    var successful_send_bytes: UInt64
    var first_receive_callback_uptime_s: Double?
    var last_receive_callback_uptime_s: Double?
    var pending_receive_armed_uptime_s: Double?
    var cycle_total: UInt64
    var cycle_capacity: Int
    var anomaly_total: UInt64
    var anomaly_capacity: Int
    var active_cycle: USBReceiveTraceCycle?
    var cycles: [USBReceiveTraceCycle]
    var anomalies: [USBReceiveTraceCycle]
}

/// Owned by stream.usb.transport, including its timer snapshot. The small
/// numeric rings are copied at most every two seconds; JSON/I/O runs on utility.
private final class USBReceiveTraceState {
    let generation: UInt64
    let started: Double
    private var ended: Double?
    private var endReason = 0 // 0 active, 1 cancelled, 2 EOF, 3 transport error
    private var offset: UInt64 = 0
    private var headerBytes: UInt64?
    private var headerMatch = 0
    private var headerScanned: UInt64 = 0
    private var receiveCalls: UInt64 = 0
    private var receiveCallbacks: UInt64 = 0
    private var successfulSendBytes: UInt64 = 0
    private var firstCallback: Double?
    private var lastCallback: Double?
    private var lastSendProcessed: Double?
    private var armed: Double?
    private var includesIdle = false
    private var current: USBReceiveTraceCycle?
    private var cycles = USBReceiveTraceRing(capacity: 1024)
    private var anomalies = USBReceiveTraceRing(capacity: 64)
    private let onEnd: (() -> Void)?
    private let onReceiveGap: ((UInt64, UInt64, UInt64, Double, Double) -> Void)?

    init(generation: UInt64, started: Double, onEnd: (() -> Void)? = nil,
         onReceiveGap: ((UInt64, UInt64, UInt64, Double, Double) -> Void)? = nil) {
        self.generation = generation; self.started = started; self.onEnd = onEnd; self.onReceiveGap = onReceiveGap
    }
    func arm(at: Double, includesIdle: Bool = false) {
        guard ended == nil else { return }
        armed = at; self.includesIdle = includesIdle; receiveCalls += 1
    }
    func received(bytes: Int, at: Double, complete: Bool, error: Bool) {
        guard ended == nil else { return }
        receiveCallbacks += 1
        let before = offset
        offset += UInt64(max(0, bytes))
        current = USBReceiveTraceCycle(sequence: receiveCallbacks, response_offset_start: before,
            response_offset_end: offset, receive_armed_uptime_s: armed, receive_callback_uptime_s: at,
            previous_receive_callback_uptime_s: lastCallback, previous_send_processed_uptime_s: lastSendProcessed,
            receive_arm_includes_idle: includesIdle ? 1 : 0, receive_complete: complete ? 1 : 0,
            receive_error: error ? 1 : 0)
        if let lastCallback, at - lastCallback >= 0.05 {
            onReceiveGap?(receiveCallbacks, before, offset, lastCallback, at)
        }
        firstCallback = firstCallback ?? at; lastCallback = at; armed = nil
    }
    // Scan only the response header terminator, never retain response bytes.
    // A missing terminator in 64 KiB is explicitly unavailable, not offset zero.
    func inspectHeader(_ data: Data) {
        guard headerBytes == nil, headerScanned < 65536 else { return }
        let delimiter: [UInt8] = [13, 10, 13, 10]
        for byte in data {
            headerScanned += 1
            if byte == delimiter[headerMatch] { headerMatch += 1 }
            else { headerMatch = byte == 13 ? 1 : 0 }
            if headerMatch == 4 { headerBytes = headerScanned; return }
            if headerScanned == 65536 { return }
        }
    }
    func sendStarted(at: Double) { current?.send_started_uptime_s = at }
    func sendProcessed(at: Double, error: Bool) {
        guard var cycle = current else { return }
        cycle.send_processed_uptime_s = at; cycle.send_error = error ? 1 : 0
        if !error { successfulSendBytes += cycle.response_offset_end - cycle.response_offset_start }
        lastSendProcessed = at; current = cycle
        completeWithoutSend()
    }
    func completeWithoutSend() {
        guard var cycle = current else { return }
        cycle.classify(); cycles.append(cycle)
        if cycle.anomaly_mask != 0 { anomalies.append(cycle) }
        current = nil
    }
    func end(reason: Int, at: Double) {
        guard ended == nil else { return }
        completeWithoutSend(); ended = at; endReason = reason
        onEnd?()
    }
    func snapshot() -> USBReceiveTraceMediaSnapshot {
        var active = current; active?.classify()
        return USBReceiveTraceMediaSnapshot(media_generation: generation, media_started_uptime_s: started,
            ended_uptime_s: ended, end_reason: endReason, response_offset_end: offset,
            response_header_bytes: headerBytes, body_first_offset: headerBytes, receive_calls: receiveCalls,
            receive_callbacks: receiveCallbacks, successful_send_bytes: successfulSendBytes,
            first_receive_callback_uptime_s: firstCallback, last_receive_callback_uptime_s: lastCallback,
            pending_receive_armed_uptime_s: armed, cycle_total: cycles.total, cycle_capacity: cycles.capacity,
            anomaly_total: anomalies.total, anomaly_capacity: anomalies.capacity, active_cycle: active,
            cycles: cycles.ordered(), anomalies: anomalies.ordered())
    }
}

private struct USBReceiveTraceSnapshot: Encodable {
    // Generations are local ordinals, NOT a cross-device identity. Pair only a
    // separately established same response; compare offsets and local durations,
    // never subtract the Mac and iPhone monotonic clocks.
    var schema = 1
    let enabled = 1
    let transport_generation: UInt64
    let transport_started_uptime_s: Double
    let snapshot_uptime_s: Double
    let transport_finished: Int
    let media_total: UInt64
    let media_capacity = 4
    let media: [USBReceiveTraceMediaSnapshot]
    var snapshot_build_ms: Double?
    var queue_probe: USBQueueProbeSnapshot?
    var snapshot_build_spans: [[Double]]?
}

private final class USBReceiveTraceRecorder {
    // Apple receive schedules one completion per call. contentProcessed marks
    // local stack processing, NOT URLSession receipt or peer acknowledgement:
    // https://developer.apple.com/documentation/network/nwconnection/receive(minimumincompletelength:maximumlength:completion:)
    // https://developer.apple.com/documentation/network/nwconnection/sendcompletion/contentprocessed(_:)
    // Exact opt-in; normal launches allocate no trace recorder or timer.
    static let enabled = ProcessInfo.processInfo.environment["GS_USB_RECEIVE_TRACE"] == "1"
    private static let writer = DispatchQueue(label: "stream.usb.trace-writer", qos: .utility)
    private static var newestWrittenStart = -Double.infinity // writer only
    private let queue: DispatchQueue
    private let generation: UInt64
    private let started = ProcessInfo.processInfo.systemUptime
    private let output: URL?
    private var timer: DispatchSourceTimer?
    private var media: [USBReceiveTraceState] = []
    private var mediaTotal: UInt64 = 0
    private var finished = false
    private var writing = false
    private var finalPending = false
    private var queueProbe: USBQueueProbe?
    private var snapshotBuildSpans: [[Double]] = []

    init(queue: DispatchQueue, generation: UInt64) {
        self.queue = queue; self.generation = generation
        output = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first?
            .appendingPathComponent("USBReceiveTrace.json")
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + 2, repeating: 2, leeway: .milliseconds(200))
        timer.setEventHandler { [weak self] in self?.publish() }
        self.timer = timer; timer.resume()
    }
    func beginMedia(at: Double) -> USBReceiveTraceState {
        mediaTotal += 1
        queueProbe?.stop()
        queueProbe = USBQueueProbe.make(enabled: USBQueueProbe.enabled, transport: queue, generation: mediaTotal)
        snapshotBuildSpans.removeAll(keepingCapacity: true)
        let state = USBReceiveTraceState(generation: mediaTotal, started: at,
            onEnd: { [weak probe = queueProbe] in probe?.stop() },
            onReceiveGap: { [weak probe = queueProbe] sequence, start, end, previous, current in
                probe?.markReceiveGap(sequence: sequence, start: start, end: end, previous: previous, current: current)
            })
        media.append(state)
        if media.count > 4 { media.removeFirst() }
        return state
    }
    func finish() {
        guard !finished else { return }
        finished = true; timer?.cancel(); timer = nil
        queueProbe?.stop()
        publish()
    }
    private func publish() {
        // At most one write and one final request: a slow filesystem cannot
        // accumulate a work item per timer tick on the forwarding queue.
        guard !writing else { finalPending = finalPending || finished; return }
        guard let output else { return }
        let buildStarted = queueProbe != nil ? ProcessInfo.processInfo.systemUptime : nil
        var snapshot = USBReceiveTraceSnapshot(transport_generation: generation,
            transport_started_uptime_s: started, snapshot_uptime_s: ProcessInfo.processInfo.systemUptime,
            transport_finished: finished ? 1 : 0, media_total: mediaTotal, media: media.map { $0.snapshot() })
        if let buildStarted {
            let ended = ProcessInfo.processInfo.systemUptime
            snapshot.snapshot_build_ms = (ended - buildStarted) * 1000
            snapshotBuildSpans.append([buildStarted, ended])
            if snapshotBuildSpans.count > 32 { snapshotBuildSpans.removeFirst() }
            snapshot.snapshot_build_spans = snapshotBuildSpans
        }
        writing = true
        if let queueProbe {
            let captured = snapshot
            queueProbe.capture { [self] probe in
                var combined = captured; combined.schema = 2; combined.queue_probe = probe
                write(combined, to: output)
            }
        } else { write(snapshot, to: output) }
    }
    private func write(_ snapshot: USBReceiveTraceSnapshot, to output: URL) {
        Self.writer.async { [self] in
            if started >= Self.newestWrittenStart, let data = try? JSONEncoder().encode(snapshot) {
                do {
                    try FileManager.default.createDirectory(at: output.deletingLastPathComponent(), withIntermediateDirectories: true)
                    try data.write(to: output, options: [.atomic])
                    Self.newestWrittenStart = started
                } catch { /* Diagnostics must not affect transport success. */ }
            }
            queue.async { [self] in
                writing = false
                if finalPending { finalPending = false; publish() }
            }
        }
    }
    deinit { timer?.cancel() }
}

// A bounded observation of dispatch scheduling, not a packet-arrival clock.
// All model state belongs to the independent observer queue; transport receives
// at most one timestamp-only probe until its acknowledgement returns.
private struct USBQueueProbeRow: Encodable {
    var sequence: UInt64
    var kind: Int // 1 enqueued, 2 coalesced while pending, 3 acknowledged
    var probe_id: UInt64
    var deadline_uptime_s: Double
    var observer_uptime_s: Double
    var enqueue_uptime_s: Double?
    var transport_uptime_s: Double?
    var acknowledgement_uptime_s: Double?
    var observer_late_ms: Double
    var transport_delay_ms: Double?
}

private struct USBQueueProbeSnapshot: Encodable {
    let media_generation: UInt64
    let started_uptime_s: Double
    let deadline_uptime_s: Double
    var snapshot_uptime_s: Double
    var stopped_uptime_s: Double?
    var stop_reason: Int // 0 active, 1 cancelled/replaced, 2 60-second bound
    var ticks: UInt64
    var missed_timer_slots: UInt64
    var coalesced_ticks: UInt64
    var acknowledged_probes: UInt64
    var discarded_pending: UInt64
    var event_total: UInt64
    var anomaly_total: UInt64
    var pending: USBQueueProbeRow?
    var events: [USBQueueProbeRow]
    var anomalies: [USBQueueProbeRow]
    var receive_gaps: [USBQueueProbeGap] = []
    let event_capacity = 256
    let anomaly_capacity = 64
}

private struct USBQueueProbeGap: Encodable {
    var receive_sequence: UInt64
    var response_offset_start: UInt64
    var response_offset_end: UInt64
    var previous_callback_uptime_s: Double
    var callback_uptime_s: Double
    var captured_uptime_s: Double
    var pending: USBQueueProbeRow?
    var events: [USBQueueProbeRow]
}

private struct USBQueueProbeModel {
    private(set) var value: USBQueueProbeSnapshot
    init(generation: UInt64, started: Double) {
        value = USBQueueProbeSnapshot(media_generation: generation, started_uptime_s: started,
            deadline_uptime_s: started + 60, snapshot_uptime_s: started, stop_reason: 0,
            ticks: 0, missed_timer_slots: 0, coalesced_ticks: 0, acknowledged_probes: 0,
            discarded_pending: 0, event_total: 0, anomaly_total: 0, events: [], anomalies: [])
    }
    mutating func tick(deadline: Double, now: Double, missedSlots: UInt64) -> USBQueueProbeRow? {
        guard value.stop_reason == 0 else { return nil }
        guard now < value.deadline_uptime_s else { stop(reason: 2, at: now); return nil }
        value.ticks += 1; value.missed_timer_slots += missedSlots
        let blocked = value.pending != nil
        if blocked { value.coalesced_ticks += 1 }
        let row = USBQueueProbeRow(sequence: value.event_total + 1, kind: blocked ? 2 : 1,
            probe_id: blocked ? value.pending!.probe_id : value.ticks,
            deadline_uptime_s: deadline, observer_uptime_s: now,
            enqueue_uptime_s: blocked ? nil : now, observer_late_ms: max(0, (now - deadline) * 1000))
        append(row)
        if blocked { return nil }
        value.pending = row
        return row
    }
    mutating func acknowledge(_ ticket: USBQueueProbeRow, generation: UInt64, transportAt: Double, now: Double) {
        if value.stop_reason == 0, now >= value.deadline_uptime_s { stop(reason: 2, at: now) }
        guard value.stop_reason == 0, generation == value.media_generation,
              value.pending?.probe_id == ticket.probe_id, let enqueued = ticket.enqueue_uptime_s else { return }
        var row = ticket; row.sequence = value.event_total + 1; row.kind = 3
        row.transport_uptime_s = transportAt; row.acknowledgement_uptime_s = now
        row.transport_delay_ms = max(0, (transportAt - enqueued) * 1000)
        value.acknowledged_probes += 1; value.pending = nil; append(row)
        for index in value.receive_gaps.indices where value.receive_gaps[index].pending?.probe_id == ticket.probe_id {
            value.receive_gaps[index].events.append(row)
            if value.receive_gaps[index].events.count > 32 { value.receive_gaps[index].events.removeFirst() }
            value.receive_gaps[index].pending = nil
        }
    }
    mutating func markReceiveGap(sequence: UInt64, start: UInt64, end: UInt64, previous: Double, current: Double, now: Double) {
        guard value.stop_reason == 0, current < value.deadline_uptime_s else { return }
        value.receive_gaps.append(USBQueueProbeGap(receive_sequence: sequence, response_offset_start: start,
            response_offset_end: end, previous_callback_uptime_s: previous, callback_uptime_s: current,
            captured_uptime_s: now, pending: value.pending, events: Array(value.events.sorted { $0.sequence < $1.sequence }.suffix(32))))
        if value.receive_gaps.count > 8 { value.receive_gaps.removeFirst() }
    }
    mutating func stop(reason: Int, at: Double) {
        guard value.stop_reason == 0 else { return }
        value.stop_reason = reason; value.stopped_uptime_s = at
        if value.pending != nil { value.discarded_pending += 1 }
        value.pending = nil
    }
    private mutating func append(_ row: USBQueueProbeRow) {
        if value.events.count < value.event_capacity { value.events.append(row) }
        else { value.events[Int(value.event_total % UInt64(value.event_capacity))] = row }
        value.event_total += 1
        if row.observer_late_ms >= 50 || (row.transport_delay_ms ?? 0) >= 50 {
            if value.anomalies.count < value.anomaly_capacity { value.anomalies.append(row) }
            else { value.anomalies[Int(value.anomaly_total % UInt64(value.anomaly_capacity))] = row }
            value.anomaly_total += 1
        }
    }
    func snapshot(at: Double) -> USBQueueProbeSnapshot {
        var copy = value; copy.snapshot_uptime_s = at
        copy.events.sort { $0.sequence < $1.sequence }; copy.anomalies.sort { $0.sequence < $1.sequence }
        return copy
    }
}

private final class USBQueueProbe {
    static let enabled = ProcessInfo.processInfo.environment["GS_USB_QUEUE_PROBE"] == "1"
    private let observer = DispatchQueue(label: "stream.usb.queue-probe", qos: .utility)
    private let transport: DispatchQueue
    private let clock: () -> Double
    private var model: USBQueueProbeModel // observer only after init
    private var nextDeadline: Double
    private var timer: DispatchSourceTimer?

    static func make(enabled: Bool, transport: DispatchQueue, generation: UInt64,
                     clock: @escaping () -> Double = { ProcessInfo.processInfo.systemUptime }) -> USBQueueProbe? {
        guard enabled else { return nil } // Disabled mode never calls the clock.
        return USBQueueProbe(transport: transport, generation: generation, clock: clock)
    }
    private init(transport: DispatchQueue, generation: UInt64, clock: @escaping () -> Double) {
        self.transport = transport; self.clock = clock
        let start = clock(); model = USBQueueProbeModel(generation: generation, started: start)
        nextDeadline = start + 0.05
        let timer = DispatchSource.makeTimerSource(queue: observer)
        timer.schedule(deadline: .now() + 0.05, repeating: 0.05, leeway: .milliseconds(5))
        timer.setEventHandler { [weak self] in self?.tick() }
        self.timer = timer; timer.resume()
    }
    private func tick() {
        let now = clock(), scheduled = nextDeadline
        let skipped = UInt64(max(0, floor((now - scheduled) / 0.05)))
        nextDeadline += Double(skipped + 1) * 0.05
        guard let ticket = model.tick(deadline: scheduled, now: now, missedSlots: skipped) else {
            if model.value.stop_reason != 0 { timer?.cancel(); timer = nil }
            return
        }
        let generation = model.value.media_generation, readClock = clock
        transport.async { [weak self] in
            guard let self else { return }
            let executed = readClock()
            self.observer.async { [weak self] in
                guard let self else { return }
                self.model.acknowledge(ticket, generation: generation, transportAt: executed, now: self.clock())
            }
        }
    }
    func stop() {
        observer.async { [self] in
            timer?.cancel(); timer = nil
            model.stop(reason: 1, at: clock())
        }
    }
    func capture(_ completion: @escaping (USBQueueProbeSnapshot) -> Void) {
        observer.async { [self] in
            let now = clock()
            if model.value.stop_reason == 0, now >= model.value.deadline_uptime_s {
                model.stop(reason: 2, at: now); timer?.cancel(); timer = nil
            }
            completion(model.snapshot(at: now))
        }
    }
    func markReceiveGap(sequence: UInt64, start: UInt64, end: UInt64, previous: Double, current: Double) {
        observer.async { [self] in
            model.markReceiveGap(sequence: sequence, start: start, end: end, previous: previous, current: current, now: clock())
        }
    }
    deinit { timer?.cancel() }
}
