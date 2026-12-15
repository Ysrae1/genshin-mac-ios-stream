import Foundation
import AVFoundation

// Test doubles only. URLProtocol intercepts startup requests without a socket.
// No player, file writer, or device is started.
final class StartupProbe {
    private let lock = NSLock()
    private var recorded: [String] = []
    let entered = DispatchSemaphore(value: 0)
    let release = DispatchSemaphore(value: 0)
    let requested = DispatchSemaphore(value: 0)
    let blockPreparation: Bool
    init(blockPreparation: Bool) { self.blockPreparation = blockPreparation }
    func record(_ event: String) { lock.lock(); recorded.append(event); lock.unlock() }
    var events: [String] { lock.lock(); defer { lock.unlock() }; return recorded }
    func prepare() {
        record("prepare_begin"); entered.signal()
        if blockPreparation { _ = release.wait(timeout: .now() + 2) }
        record("prepare_end")
    }
}
final class StartupURLProtocol: URLProtocol {
    static var nextProbe: StartupProbe?
    private var probe: StartupProbe?
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        probe = Self.nextProbe
        probe?.record("request"); probe?.requested.signal()
        // Hold the intercepted request until NativeStream.stop() cancels it.
    }
    override func stopLoading() { probe?.record("request_cancelled") }
}
final class NativeMedia {
    var onExposureFailure: (() -> Void)?
    func setLocalExposure(_ value: Int) {}
    static var nextProbe: StartupProbe?
    private let probe: StartupProbe?
    var onVideo: ((CGSize) -> Void)?
    var onAudioError: (() -> Void)?
    init(layer: AVSampleBufferDisplayLayer, diagnostics: ClientDiagnostics) { probe = Self.nextProbe }
    func prepareAudio() { probe?.prepare() }
    static var rejectMedia = false
    func consume(_ packet: StreamPacket) throws {
        if Self.rejectMedia { throw StreamProtocolError.invalidVideo }
    }
    func stop() { probe?.record("media_stop") }
}
final class ClientDiagnostics {
    private let lock = NSLock()
    private var fields: [String: Double] = [:]
    private var reasons: [String] = []
    func count(_ key: String, by value: Double = 1) {}
    func observe(_ key: String, _ value: Double) {}
    func recordAVPacket(kind: Int, sourceTimestamp: UInt64) {}
    func recordAVPathEvent(_ fields: [String: Double]) {}
    func gauge(_ key: String, _ value: Double) { setGauges([key: value]) }
    func setGauges(_ values: [String: Double]) {
        lock.lock(); fields.merge(values) { _, new in new }; lock.unlock()
    }
    func recordConnectionFailure(_ fields: [String: Double]) { setGauges(fields) }
    func recordSessionEnd(_ reason: SessionEndReason, fields: [String: Double]) {}
    func finish(_ reason: String) { lock.lock(); reasons.append(reason); lock.unlock() }
    var snapshot: ([String: Double], [String]) {
        lock.lock(); defer { lock.unlock() }; return (fields, reasons)
    }
}

@main struct NetworkFailureTests {
    static var checks = 0
    static func check(_ condition: @autoclosure () -> Bool, _ name: String) {
        guard condition() else { fatalError("FAIL: \(name)") }
        checks += 1
    }
    static func waitForMain(_ condition: () -> Bool) {
        let deadline = Date(timeIntervalSinceNow: 2)
        while !condition() && Date() < deadline { RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.005)) }
    }
    static func startupStream(_ probe: StartupProbe) -> NativeStream {
        NativeMedia.nextProbe = probe; StartupURLProtocol.nextProbe = probe
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [StartupURLProtocol.self]
        return NativeStream(layer: AVSampleBufferDisplayLayer(), diagnostics: ClientDiagnostics(), configuration: configuration)
    }
    static func checkStartupLifecycle() {
        let request = URLRequest(url: URL(string: "startup-test://media/stream")!)

        let success = StartupProbe(blockPreparation: true)
        let stream = startupStream(success)
        stream.start(request)
        check(success.entered.wait(timeout: .now() + 2) == .success, "preparation runs off the caller before request startup")
        check(!success.events.contains("request"), "no media request while audio preparation is blocked")
        success.release.signal()
        check(success.requested.wait(timeout: .now() + 2) == .success, "request starts after successful preparation")
        check(Array(success.events.prefix(3)) == ["prepare_begin", "prepare_end", "request"], "engine preparation precedes request resume")
        var stopped = false
        stream.stop { success.record("stop_completion"); stopped = true }
        waitForMain { stopped }
        check(stopped, "prepared stream stop barrier completes")
        check(success.events.firstIndex(of: "media_stop")! < success.events.firstIndex(of: "stop_completion")!, "stop completion follows media teardown")

        let cancelled = StartupProbe(blockPreparation: true)
        let cancelledStream = startupStream(cancelled)
        cancelledStream.start(request)
        check(cancelled.entered.wait(timeout: .now() + 2) == .success, "cancellation case enters preparation")
        var cancelledComplete = false
        cancelledStream.stop { cancelled.record("stop_completion"); cancelledComplete = true }
        RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.02))
        check(!cancelledComplete, "stop completion waits for in-flight preparation")
        check(!cancelled.events.contains("media_stop"), "teardown does not race preparation")
        cancelled.release.signal()
        waitForMain { cancelledComplete }
        check(cancelledComplete, "cancelled preparation releases the existing stop barrier")
        check(!cancelled.events.contains("request"), "stop during preparation prevents a late request")
        check(cancelled.events == ["prepare_begin", "prepare_end", "media_stop", "stop_completion"], "cancelled preparation and teardown remain serial")

        let alreadyStopped = StartupProbe(blockPreparation: false)
        let stoppedStream = startupStream(alreadyStopped)
        var stopBeforeStartComplete = false
        stoppedStream.stop { stopBeforeStartComplete = true }
        stoppedStream.start(request)
        waitForMain { stopBeforeStartComplete }
        check(stopBeforeStartComplete, "stop before start completes")
        check(alreadyStopped.events == ["media_stop"], "already stopped stream cannot prepare or request media")
        NativeMedia.nextProbe = nil; StartupURLProtocol.nextProbe = nil
    }
    static func checkLongLivedStreamConfiguration() {
        let configuration = URLSessionConfiguration.ephemeral
        let platformResourceTimeout = configuration.timeoutIntervalForResource
        NativeStream.configureStreamingSession(configuration)
        check(configuration.timeoutIntervalForRequest == 8, "stream still has an eight-second no-data timeout")
        check(configuration.timeoutIntervalForResource == platformResourceTimeout,
              "stream preserves the platform resource policy instead of adding a 60-minute cap")
        check(configuration.timeoutIntervalForResource > 7201,
              "resource policy covers more than two hours")
    }
    // Advance the application's activity clock. URLSession's own timer runs
    // in wall time and is exercised separately by LongStreamLoopback.py.
    static func checkTwoHours(session: URLSession, task: URLSessionDataTask, packet: Data) {
        var uptime = 0.0
        let diagnostics = ClientDiagnostics()
        let stream = NativeStream(layer: AVSampleBufferDisplayLayer(), diagnostics: diagnostics,
                                  mediaClock: { uptime })
        var received = 0
        stream.onMediaPacket = { _ in received += 1 }
        for tick in 0...14_402 {
            uptime = Double(tick) / 2
            if tick > 0 { precondition(stream.mediaIdleInterval() == 0.5) }
            var data = packet
            var pts = UInt64(tick * 500_000).bigEndian
            withUnsafeBytes(of: &pts) { data.replaceSubrange(8..<16, with: $0) }
            stream.urlSession(session, dataTask: task, didReceive: data)
            precondition(stream.mediaIdleInterval() == 0 && stream.isHealthy)
        }
        check(received == 14_403 && diagnostics.snapshot.1.isEmpty, "one active parser across 60 and 120 minutes")
        uptime += 1.3
        stream.urlSession(session, dataTask: task, didReceive: Data("GSA".utf8))
        check((stream.mediaIdleInterval() ?? 0) > 1.2, "partial bytes after two hours do not mask silence")
        stream.urlSession(session, task: task, didCompleteWithError: URLError(.networkConnectionLost))
        check(!stream.isHealthy && diagnostics.snapshot.1 == ["stream_failed"], "transport failure after two hours")
        stream.stop()
    }
    static func checkLoopback(port: UInt16) {
        for mode in ["capped", "continuous", "broken"] {
            let config = URLSessionConfiguration.ephemeral
            if mode == "capped" { config.timeoutIntervalForResource = 2 }
            let diagnostics = ClientDiagnostics()
            let stream = NativeStream(layer: AVSampleBufferDisplayLayer(), diagnostics: diagnostics, configuration: config)
            let probe = StartupProbe(blockPreparation: false)
            stream.onMediaPacket = { _ in probe.record("packet") }
            var failures = 0
            stream.onFailure = { _ in failures += 1 }
            let start = ProcessInfo.processInfo.systemUptime
            stream.start(URLRequest(url: URL(string: "http://127.0.0.1:\(port)/\(mode)")!, timeoutInterval: 0.65))
            let limit = mode == "continuous" ? 9.5 : 5.0
            while failures == 0 && ProcessInfo.processInfo.systemUptime - start < limit {
                RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.02))
            }
            let code = diagnostics.snapshot.0["connection_failure_code"]
            print(mode, "packets", probe.events.count, "elapsed", ProcessInfo.processInfo.systemUptime - start,
                  "failures", failures, "URL error", code as Any)
            check(probe.events.count >= 2, "valid media arrived before check")
            switch mode {
            case "capped":
                check(failures == 1 && code == Double(NSURLErrorTimedOut), "short total deadline interrupts active transfer")
            case "continuous":
                check(failures == 0 && stream.isHealthy && (stream.mediaIdleInterval() ?? 10) < 1.2,
                      "continuous transfer survives both shortened resource and eight-second request intervals")
            default:
                check(failures == 1 && !stream.isHealthy && code != nil && code != Double(NSURLErrorTimedOut),
                      "truncated HTTP response triggers failure before timeout")
            }
            var stopped = false
            stream.stop { stopped = true }
            waitForMain { stopped }
            check(stopped && failures == (mode == "continuous" ? 0 : 1), "no duplicate or user-initiated failure")
        }
    }
    static func main() throws {
        if CommandLine.arguments.count == 3 && CommandLine.arguments[1] == "--loopback" {
            checkLoopback(port: UInt16(CommandLine.arguments[2])!)
            return
        }
        let timeout = NSError(domain: NSURLErrorDomain, code: NSURLErrorTimedOut,
                              userInfo: [NSURLErrorFailingURLErrorKey: URL(string: "http://127.0.0.1/private")!])
        for operation in [ConnectionFailure.Operation.session, .frame, .stream] {
            let failure = ConnectionFailure(timeout, operation: operation, elapsed: 0.68, requestTimeout: 0.65)
            check(failure.isTimeout, "URL loading timeout classified for \(operation)")
            check(failure.diagnosticFields["connection_failure_operation"] == Double(operation.rawValue), "distinct failure operation")
            check(failure.diagnosticFields["connection_failure_elapsed_ms"] == 680, "failed request duration is retained")
            check(failure.diagnosticFields["connection_failure_request_timeout_ms"] == 650, "configured timeout is retained without changing it")
            let encoded = try JSONSerialization.data(withJSONObject: failure.diagnosticFields)
            check(!String(decoding: encoded, as: UTF8.self).contains("127.0.0.1"), "failure diagnostics omit NSError URL metadata")
        }
        for (code, expected) in [("session_not_owned", true), ("invalid_lifecycle", false), ("controller_busy", false)] {
            let failure = ConnectionFailure(SessionError.http(409, code), operation: .frame, elapsed: 0, requestTimeout: 0.65)
            check(failure.permitsInputLeaseRecovery == expected, "only lost ownership can trigger HTTP recovery")
        }
        let unrelated = ConnectionFailure(NSError(domain: "test.other", code: NSURLErrorTimedOut),
                                          operation: .frame, elapsed: 0, requestTimeout: 0.65)
        check(!unrelated.isTimeout, "numeric error codes from another domain are not URL timeouts")
        check(!unrelated.permitsInputLeaseRecovery, "unrelated error domains cannot trigger lease recovery")
        for operation in [ConnectionFailure.Operation.session, .frame, .stream] {
            for code in [NSURLErrorTimedOut, NSURLErrorNetworkConnectionLost, NSURLErrorCancelled, NSURLErrorNotConnectedToInternet] {
                let failure = ConnectionFailure(NSError(domain: NSURLErrorDomain, code: code),
                    operation: operation, elapsed: 0.005, requestTimeout: 0.65)
                check(failure.permitsInputLeaseRecovery == (operation == .frame && [NSURLErrorTimedOut, NSURLErrorNetworkConnectionLost].contains(code)),
                      "only the two observed ambiguous frame failures permit lease recovery")
            }
        }
        check(ConnectionFailure(timeout, operation: .session, elapsed: 0, requestTimeout: 5).message !=
              ConnectionFailure(timeout, operation: .stream, elapsed: 0, requestTimeout: 8).message, "visible messages distinguish connection and streaming timeout")

        let session = URLSession(configuration: .ephemeral)
        defer { session.invalidateAndCancel() }
        let task = session.dataTask(with: URL(string: "http://127.0.0.1/unused")!) // Never resumed.
        let diagnostics = ClientDiagnostics()
        let stream = NativeStream(layer: AVSampleBufferDisplayLayer(), diagnostics: diagnostics)
        stream.urlSession(session, dataTask: task, didReceive: Data("GSV".utf8))
        check(stream.mediaIdleInterval() == nil, "partial bytes do not keep media alive")
        stream.urlSession(session, task: task, didCompleteWithError: timeout)
        check(diagnostics.snapshot.0["connection_failure_code"] == Double(NSURLErrorTimedOut), "transport timeout survives an incomplete media packet")
        check(diagnostics.snapshot.1 == ["stream_failed"], "transport failure finalizes exactly once")
        var stopCompleted = false
        stream.stop { stopCompleted = true }
        RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.05))
        check(stopCompleted, "stop completion runs even after prior stream failure")
        check(diagnostics.snapshot.1 == ["stream_failed"], "subsequent stop preserves stream failure state")

        let cancelledDiagnostics = ClientDiagnostics()
        let cancelledStream = NativeStream(layer: AVSampleBufferDisplayLayer(), diagnostics: cancelledDiagnostics)
        cancelledStream.urlSession(session, task: task, didCompleteWithError: URLError(.cancelled))
        check(cancelledDiagnostics.snapshot.1.isEmpty, "expected URL cancellation is not a reported stream failure")
        cancelledStream.stop()
        let mediaStream = NativeStream(layer: AVSampleBufferDisplayLayer(), diagnostics: ClientDiagnostics())
        var packet = Data("GSA1".utf8)
        for value: UInt32 in [8, 0, 0, 48_000, 2] {
            var bigEndian = value.bigEndian
            withUnsafeBytes(of: &bigEndian) { packet.append(contentsOf: $0) }
        }
        packet.append(Data(repeating: 0, count: 8))
        mediaStream.urlSession(session, dataTask: task, didReceive: packet)
        let acceptedAt = ProcessInfo.processInfo.systemUptime
        check((mediaStream.mediaIdleInterval(at: acceptedAt) ?? .infinity) < 0.1, "complete valid audio records activity")
        check((mediaStream.mediaIdleInterval(at: acceptedAt + 1.3) ?? 0) > 1.2, "complete media silence still expires")
        mediaStream.stop()
        check(mediaStream.mediaIdleInterval() == nil, "stop invalidates recent activity immediately")
        check(!mediaStream.isHealthy, "stopped stream is unhealthy before asynchronous teardown")
        let rejectedStream = NativeStream(layer: AVSampleBufferDisplayLayer(), diagnostics: ClientDiagnostics())
        NativeMedia.rejectMedia = true
        rejectedStream.urlSession(session, dataTask: task, didReceive: packet)
        NativeMedia.rejectMedia = false
        check(rejectedStream.mediaIdleInterval() == nil && !rejectedStream.isHealthy, "consume failure cannot count as valid media")
        rejectedStream.stop()
        checkStartupLifecycle()
        checkLongLivedStreamConfiguration()
        checkTwoHours(session: session, task: task, packet: packet)
        print("Passed \(checks) network failure checks (synthetic callbacks; no live network/device test).")
    }
}
