import Foundation

@main struct AVPathArchiveTests {
    private static var checks = 0
    private static func check(_ value: @autoclosure () -> Bool, _ name: String) {
        guard value() else { fatalError("FAIL: \(name)") }; checks += 1
    }
    private static func wait(_ operation: (@escaping () -> Void) -> Void) {
        let done = DispatchSemaphore(value: 0)
        operation { done.signal() }
        check(done.wait(timeout: .now() + 3) == .success, "bounded real writer completion")
    }
    private static func finish(_ value: ClientDiagnostics, in cache: URL) {
        wait { value.finish("stopped", completion: $0) }
        // End is enqueued onto the same real archive writer after finish has
        // submitted its media archive. This is a bounded I/O completion barrier.
        let barrier = ClientDiagnostics(cacheDirectory: cache, startsTimer: false)
        wait { barrier.recordSessionEnd(.requested, fields: [:], completion: $0) }
    }
    private static func read(_ name: String, in cache: URL) throws -> [String: Any] {
        try JSONSerialization.jsonObject(with: Data(contentsOf: cache.appendingPathComponent(name))) as! [String: Any]
    }
    private static func sessions(in cache: URL) throws -> [[String: Any]] {
        try read("AVPathSessions.json", in: cache)["sessions"] as! [[String: Any]]
    }
    private static func isFiniteNumeric(_ value: Any) -> Bool {
        if let number = value as? NSNumber { return number.doubleValue.isFinite }
        if let dictionary = value as? [String: Any] { return dictionary.values.allSatisfy(isFiniteNumeric) }
        if let array = value as? [Any] { return array.allSatisfy(isFiniteNumeric) }
        return false
    }
    private static func checkStats() {
        let meter = ClientDiagnostics(startsTimer: false)
        var stats = StreamStats()
        func receive(_ hevc: Bool, count: Int) {
            for _ in 0..<count {
                meter.receivedVideo(hevc: hevc, width: 2622, height: 1206, bytes: 125_000)
            }
        }
        receive(false, count: 1)
        let first = meter.videoTotals().generation
        meter.recordRenderer(.init(time: 1, total: 200, dropped: 10, delayMS: 120), generation: first)
        stats.sample(meter.videoTotals(), target: 160_000_000, now: 1)
        check(stats.mbps == nil && stats.fps == nil, "first interval waits")
        receive(false, count: 240)
        meter.recordAVPacket(kind: 2, sourceTimestamp: 700)
        meter.recordRenderer(.init(time: 3, total: 400, dropped: 12, delayMS: 516), generation: first)
        stats.sample(meter.videoTotals(), target: 160_000_000, now: 3)
        check(stats.mbps == 120 && stats.fps == 120, "video payload only over measured time")
        check(stats.dropPercent == 1 && stats.delayMS == 2, "render deltas per displayed frame")
        receive(false, count: 20)
        stats.sample(meter.videoTotals(), target: 20_000_000, now: 4)
        check(stats.mbps == nil && stats.fps == 20, "discard mixed bitrate interval")
        receive(true, count: 2)
        meter.recordRenderer(.init(time: 5, total: 450, dropped: 12, delayMS: 550), generation: first)
        stats.sample(meter.videoTotals(), target: 20_000_000, now: 5)
        check(meter.videoTotals().hevc && meter.videoTotals().renderer == nil, "ignore stale format callback")
        check(stats.mbps == nil && stats.dropPercent == nil, "codec resets rates")
        stats.sample(meter.videoTotals(), target: 20_000_000, now: 6)
        check(stats.mbps == 0 && stats.fps == 0 && stats.delayMS == nil, "no frames")
        stats.sample(meter.videoTotals(), target: 20_000_000, now: 14)
        check(stats.fps == nil, "suspended timer resets baseline")
        let sdr = meter.videoTotals()
        check(sdr.formatLabel == "HEVC", "GSH1 alone cannot signal HDR")
        meter.setReceivedHDR(true)
        let pq = meter.videoTotals()
        check(pq.formatLabel == "HEVC HDR" && pq.generation != sdr.generation, "HDR resets sample interval")
        meter.setReceivedHDR(true)
        check(meter.videoTotals().generation == pq.generation, "same format keyframe")
        meter.setReceivedHDR(false)
        check(meter.videoTotals().formatLabel == "HEVC", "SDR restores normal HEVC")
        receive(false, count: 1)
        meter.setReceivedHDR(true)
        check(!meter.videoTotals().hdrPQ && meter.videoTotals().formatLabel == "H.264", "AVC cannot inherit PQ")
    }
    static func main() throws {
        checkStats()
        let cache = FileManager.default.temporaryDirectory.appendingPathComponent("av-path-sessions-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: cache) }
        let a = ClientDiagnostics(cacheDirectory: cache, startsTimer: false)
        a.recordAVPacket(kind: 1, sourceTimestamp: 0)
        a.recordAVPacket(kind: 1, sourceTimestamp: 17000)
        a.recordAVPacket(kind: 2, sourceTimestamp: 12345)
        a.recordAVPacket(kind: 2, sourceTimestamp: 32345)
        a.count("video_received_packets", by: 2); a.count("audio_received_packets", by: 2)
        a.count("bad_count", by: .infinity)
        a.observe("overflow_sample", .greatestFiniteMagnitude)
        a.observe("overflow_sample", .greatestFiniteMagnitude)
        finish(a, in: cache)
        let first = try read("LastAVPathSession.json", in: cache)
        let aStart = first["started_uptime_s"] as! Double
        let pts = first["av_path_source_pts"] as! [String: Double]
        check(pts == ["video_first_us": 0, "video_last_us": 17000, "audio_first_us": 12345, "audio_last_us": 32345], "normal packets without anomaly events retain real per-kind PTS bounds")
        check(first["session_started_uptime_s"] as? Double == aStart, "session start is explicit and compatible")
        check(first["av_path_received_packets"] as? Double == 4 && first["av_path_event_sequence"] as? Double == 0, "actual media packets qualify without manufacturing anomaly events")
        check(isFiniteNumeric(first), "archive contains finite numbers only even when a sample sum overflows")

        let b = ClientDiagnostics(cacheDirectory: cache, startsTimer: false)
        b.recordAVPacket(kind: 1, sourceTimestamp: 9155)
        for index in 0..<70 { b.recordAVPathEvent(["stage": 6, "packet_kind": 1, "source_timestamp_us": Double(index), "private_field": 1, "consume_ms": .nan]) }
        finish(b, in: cache)
        let second = try read("LastAVPathSession.json", in: cache)
        let bStart = second["started_uptime_s"] as! Double
        let events = second["av_path_recent_events"] as! [[String: Double]]
        check(events.count == 64 && events.first?["sequence"] == 7 && events.last?["sequence"] == 70, "per-session anomaly ring remains bounded and reports truncation sequence")
        check(events.allSatisfy { $0["private_field"] == nil && $0["consume_ms"] == nil }, "anomaly whitelist and finite filtering remain active")

        let c = ClientDiagnostics(cacheDirectory: cache, startsTimer: false)
        wait { c.recordConnectionFailure(["connection_failure_operation": 3, "connection_failure_code": -1004], completion: $0) }
        finish(c, in: cache)
        let afterEmpty = try read("LastAVPathSession.json", in: cache)
        check(afterEmpty["started_uptime_s"] as? Double == bStart, "zero-packet failure C cannot replace B media archive")
        let afterEmptySessions = try sessions(in: cache)
        check(afterEmptySessions.count == 2, "zero-packet sessions do not consume a retained slot")

        // Deliberately deliver older A's writer after both B and empty C.
        finish(a, in: cache)
        let afterLateA = try read("LastAVPathSession.json", in: cache)
        let afterLateSessions = try sessions(in: cache)
        check(afterLateA["started_uptime_s"] as? Double == bStart, "late older-session finish cannot replace latest media compatibility file")
        check(afterLateSessions.map { $0["started_uptime_s"] as! Double } == [aStart, bStart], "late A is deduplicated and sessions stay sorted by start")

        var expected = [aStart, bStart]
        for index in 0..<4 {
            let next = ClientDiagnostics(cacheDirectory: cache, startsTimer: false)
            next.recordAVPacket(kind: 2, sourceTimestamp: UInt64(50000 + index * 20000))
            finish(next, in: cache)
            expected.append(try read("LastAVPathSession.json", in: cache)["started_uptime_s"] as! Double)
        }
        finish(a, in: cache)
        let bounded = try sessions(in: cache)
        check(bounded.count == 4 && bounded.map { $0["started_uptime_s"] as! Double } == Array(expected.suffix(4)), "retain exactly four most recent media sessions, including audio-only, despite late old writes")
        let newest = try read("LastAVPathSession.json", in: cache)
        check(newest["started_uptime_s"] as? Double == expected.last, "compatibility archive stays on newest retained media session")
        check(bounded.allSatisfy(isFiniteNumeric), "every retained record contains finite numeric data")
        for name in ["AVPathSessions.json", "LastAVPathSession.json"] {
            let mode = try FileManager.default.attributesOfItem(atPath: cache.appendingPathComponent(name).path)[.posixPermissions] as! NSNumber
            check(mode.intValue == 0o600, "media archives keep mode 600")
        }
        let residue = try FileManager.default.contentsOfDirectory(atPath: cache.path).filter { $0.hasSuffix(".tmp") }
        check(residue.isEmpty, "atomic media archive writes leave no temporary files")
        print("Passed \(checks) media-session archive checks (real diagnostics, isolated cache; no device/network).")
    }
}
