import Foundation

@main struct ConnectionFailureArchiveTests {
    private static var checks = 0
    private static func check(_ condition: @autoclosure () -> Bool, _ name: String) {
        guard condition() else { fatalError("FAIL: \(name)") }
        checks += 1
    }
    private static func wait(_ operation: (@escaping () -> Void) -> Void) {
        let done = DispatchSemaphore(value: 0)
        operation { done.signal() }
        check(done.wait(timeout: .now() + 3) == .success, "bounded asynchronous writer completion")
    }
    static func main() throws {
        let cache = FileManager.default.temporaryDirectory.appendingPathComponent("connection-failure-tests-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: cache) }
        let archive = cache.appendingPathComponent("LastConnectionFailure.json")
        let first = ClientDiagnostics(cacheDirectory: cache, startsTimer: false)
        wait { done in first.recordConnectionFailure([
            "connection_failure_operation": 2, "connection_failure_code": -1001,
            "connection_failure_timeout": 1, "connection_failure_elapsed_ms": 654,
            "connection_failure_recovery_outcome": 1,
            "connection_failure_video_idle_ms": .infinity,
            "connection_failure_request_timeout_ms": .nan,
            "connection_failure_token_123": 456, "private_address": 123
        ], completion: done) }
        let original = try Data(contentsOf: archive)
        let json = try JSONSerialization.jsonObject(with: original) as! [String: Double]
        check(json["connection_failure_code"] == -1001, "original URL error code retained")
        check(json["connection_failure_recovery_outcome"] == 1, "fixed recovery status retained")
        check(json["connection_failure_video_idle_ms"] == nil && json["connection_failure_request_timeout_ms"] == nil, "nonfinite values omitted")
        check(json["connection_failure_token_123"] == nil && json["private_address"] == nil, "unapproved keys including prefixed private keys omitted")
        check(json["schema"] == 1 && json["failure_uptime_s"] != nil, "archive includes numeric schema and monotonic event timestamp")
        let permissions = try FileManager.default.attributesOfItem(atPath: archive.path)[.posixPermissions] as! NSNumber
        check(permissions.intValue == 0o600, "archive is private mode 600")
        wait { first.finish("stopped", completion: $0) }
        let next = ClientDiagnostics(cacheDirectory: cache, startsTimer: false)
        next.gauge("input_active_contacts", 1)
        wait { next.finish("running", completion: $0) }
        let afterReconnect = try Data(contentsOf: archive)
        check(afterReconnect == original, "reconnect and old finish preserve failure archive")
        let periodic = try JSONSerialization.jsonObject(with: Data(contentsOf: cache.appendingPathComponent("NativeStreamDiagnostics.json"))) as! [String: Any]
        check(periodic["state"] as? String == "running", "ordinary session snapshot still advances independently")

        // Both instances enqueue directly into the same writer, never through
        // their differently scheduled per-session snapshot queues.
        for index in 0..<20 {
            first.recordConnectionFailure(["connection_failure_code": Double(index)])
        }
        wait { done in next.recordConnectionFailure([
            "connection_failure_code": -1001, "connection_failure_recovery_outcome": 2,
            "connection_failure_recovery_elapsed_ms": 43,
            "connection_failure_recovery_url_error": 0,
            "connection_failure_recovery_error_code": 0
        ], completion: done) }
        let latest = try JSONSerialization.jsonObject(with: Data(contentsOf: archive)) as! [String: Double]
        check(latest["connection_failure_code"] == -1001 && latest["connection_failure_recovery_outcome"] == 2, "newest queued session record wins after earlier writes")
        check(latest["connection_failure_recovery_elapsed_ms"] == 43, "recovery result allowlist is preserved")
        let finalBytes = try Data(contentsOf: archive)
        wait { done in first.recordConnectionFailure(["not_allowed": 1], completion: done) }
        let afterInvalidEvent = try Data(contentsOf: archive)
        check(afterInvalidEvent == finalBytes, "empty filtered event does not erase last failure")
        let endArchive = cache.appendingPathComponent("LastSessionEnd.json")
        wait { done in next.recordSessionEnd(.background, fields: [
            "session_end_received_video": 1, "session_end_video_idle_ms": 8,
            "session_end_stream_healthy": 1, "session_end_has_lease": 1,
            "session_end_pending_frames": .infinity, "message": 1, "URL": 1, "token": 1
        ], completion: done) }
        let endBytes = try Data(contentsOf: endArchive)
        let ended = try JSONSerialization.jsonObject(with: endBytes) as! [String: Double]
        check(ended["session_end_reason"] == Double(SessionEndReason.background.rawValue), "fixed numeric explicit end reason retained")
        check(ended["session_started_uptime_s"] == latest["session_started_uptime_s"], "end and HTTP failure correlate by actual session start")
        check(ended["end_uptime_s"] != nil && ended["schema"] == 1, "end record has numeric schema and monotonic end time")
        check(ended["message"] == nil && ended["URL"] == nil && ended["token"] == nil && ended["session_end_pending_frames"] == nil, "end archive omits private and nonfinite fields")
        let failureAfterEnd = try Data(contentsOf: archive)
        check(failureAfterEnd == finalBytes, "explicit session end preserves the separate failure archive")
        wait { done in next.recordSessionEnd(.requested, fields: [:], completion: done) }
        let afterDuplicateEnd = try Data(contentsOf: endArchive)
        check(afterDuplicateEnd == endBytes, "duplicate end cannot replace the original reason")
        wait { done in first.recordSessionEnd(.frameRequestFailed, fields: [:], completion: done) }
        let afterOlderEnd = try Data(contentsOf: endArchive)
        check(afterOlderEnd == endBytes, "late end from an older session cannot replace current session end")
        let last = ClientDiagnostics(cacheDirectory: cache, startsTimer: false)
        wait { done in last.recordSessionEnd(.requested, fields: [:], completion: done) }
        let lastEnd = try JSONSerialization.jsonObject(with: Data(contentsOf: endArchive)) as! [String: Double]
        check(lastEnd["session_started_uptime_s"] != latest["session_started_uptime_s"], "a new session without an HTTP failure remains distinguishable from the older failure")
        let failureAfterManualExit = try Data(contentsOf: archive)
        check(failureAfterManualExit == finalBytes, "later manual exit does not erase previous failure evidence")
        let endPermissions = try FileManager.default.attributesOfItem(atPath: endArchive.path)[.posixPermissions] as! NSNumber
        check(endPermissions.intValue == 0o600, "end archive is private mode 600")
        // Reproduce frame failure -> synchronous controller end -> late stream
        // -1004/cancellation. The latter must not replace either file or gauges.
        let failedFrame = ClientDiagnostics(cacheDirectory: cache, startsTimer: false)
        let frame409 = ConnectionFailure(SessionError.http(409, "session_not_owned"),
            operation: .frame, elapsed: 0.05, requestTimeout: 0.65)
        wait { failedFrame.recordConnectionFailure(frame409.diagnosticFields, completion: $0) }
        wait { failedFrame.recordConnectionFailure(["connection_failure_recovery_outcome": 2], completion: $0) }
        let beforeEnd = try Data(contentsOf: archive)
        let retained = try JSONSerialization.jsonObject(with: beforeEnd) as! [String: Double]
        check(retained["connection_failure_operation"] == 2 && retained["connection_failure_code"] == frame409.diagnosticFields["connection_failure_code"], "actual frame409 diagnostic remains when recovery outcome updates before end")
        check(retained["connection_failure_recovery_outcome"] == 2, "pre-end recovery update is retained")
        failedFrame.recordSessionEnd(.frameRequestFailed, fields: ["session_end_received_video": 0])
        // No wait for the end-file writer: termination must block the next call synchronously.
        for code in [NSURLErrorCannotConnectToHost, NSURLErrorCancelled] {
            let late = ConnectionFailure(NSError(domain: NSURLErrorDomain, code: code),
                operation: .stream, elapsed: 0.017, requestTimeout: 8)
            wait { failedFrame.recordConnectionFailure(late.diagnosticFields, completion: $0) }
        }
        wait { failedFrame.finish("stream_failed", completion: $0) }
        let afterLateStream = try Data(contentsOf: archive)
        check(afterLateStream == beforeEnd, "late stream -1004 and cancellation cannot overwrite frame failure after synchronous end")
        let latePeriodic = try JSONSerialization.jsonObject(with: Data(contentsOf: cache.appendingPathComponent("NativeStreamDiagnostics.json"))) as! [String: Any]
        let lateGauges = latePeriodic["gauges"] as! [String: Double]
        check(lateGauges["connection_failure_operation"] == 2 && lateGauges["connection_failure_recovery_outcome"] == 2, "late stream errors also leave in-memory failure gauges intact")
        let residue = try FileManager.default.contentsOfDirectory(atPath: cache.path).filter { $0.hasSuffix(".tmp") }
        check(residue.isEmpty, "atomic replacement leaves no temporary files")
        print("Passed \(checks) failure archive checks (isolated temporary cache; no device or network).")
    }
}
