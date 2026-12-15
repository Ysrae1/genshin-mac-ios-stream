import Foundation
import AVFoundation

private final class FrameMotionSource: MotionInputSource {
    var isAvailable = true
    var latestReading: MotionReading?
    var starts = 0
    var stops = 0
    func start(interval: TimeInterval) { starts += 1 }
    func stop() { stops += 1 }
}

@main private enum MotionFrameTests {
    static var checks = 0
    static let capability: [String: Any] = ["version": 1, "input": "frame", "game_delivery": false]
    static let frameID = UUID(uuidString: "89265FF4-DC36-4A19-B9D1-89AB78D46011")!
    static func check(_ value: @autoclosure () -> Bool, _ message: String) {
        checks += 1; guard value() else { fatalError(message) }
    }
    static func sample(_ timestamp: Double, rate: Double = 1, optional: Bool = true) -> MotionSample {
        MotionSample(reading: MotionReading(timestamp: timestamp,
            rotationRate: MotionVector3(x: rate, y: -2.5, z: 0.125),
            attitude: optional ? MotionQuaternion(x: 0, y: 0, z: 0, w: 1) : nil,
            gravity: optional ? MotionVector3(x: 0, y: -1, z: 0) : nil,
            userAcceleration: optional ? MotionVector3(x: 0.25, y: 0, z: 0) : nil),
            referenceFrameID: frameID, interfaceOrientation: .landscapeRight)
    }
    static func motionFrames() -> [RecoveryProtocol.Record] {
        RecoveryProtocol.snapshot().filter { $0.path == "frame" && $0.body["motion"] != nil }
    }
    static func payload(_ record: RecoveryProtocol.Record) -> [String: Any] { record.body["motion"] as! [String: Any] }

    static func checkBufferAndWire() throws {
        for value: [String: Any] in [[:], ["version": 2, "input": "frame", "game_delivery": false],
            ["version": true, "input": "frame", "game_delivery": false],
            ["version": 1, "input": "frame", "game_delivery": 0],
            ["version": 1, "input": "other", "game_delivery": false],
            ["version": 1, "input": "frame"]] {
            check(!MotionCapability.accepts(["capabilities": ["motion": value]]), "unsupported capability must fail closed")
        }
        check(!MotionCapability.accepts([:]), "legacy reply is compatible and disabled")
        check(MotionCapability.accepts(["capabilities": ["motion": capability]]), "exact v1 host-collection capability")
        check(MotionCapability.accepts(["capabilities": ["motion": ["version": 1, "input": "frame", "game_delivery": true]]]), "game delivery capability does not disable compatible wire")
        var buffer = MotionFrameBuffer()
        buffer.replace(sample(10)); buffer.replace(sample(10.01, rate: 2))
        let first = buffer.take(at: 10.01)!
        check(first.sequence == 1 && first.rotationRate.x == 2, "only latest pending data sent")
        check(buffer.pending == nil && buffer.take(at: 10.02) == nil, "sent sample never replays")
        buffer.replace(sample(10.02))
        check(buffer.take(at: 10.02) == nil && buffer.pending != nil, "motion throttle leaves only latest pending")
        check(buffer.take(at: 10.03)?.sequence == 2, "send cadence never exceeds sixty Hz")
        buffer.replace(sample(10.04)); buffer.clear()
        buffer.replace(sample(10.06))
        check(buffer.take(at: 10.06)?.sequence == 3, "pause and orientation clear do not reuse same-lease sequence")
        buffer.replace(sample(10.07))
        check(buffer.take(at: 10.2) == nil && buffer.pending == nil, "stale queued sample drops at send time")
        buffer.replace(sample(11))
        check(buffer.take(at: 10.3) == nil, "future timestamp rejected")
        buffer.resetLease(); buffer.replace(sample(20))
        check(buffer.take(at: 20)?.sequence == 1, "new lease restarts sequence")
        let data = try JSONEncoder().encode(MotionFramePayload(sample: sample(123.5), sequence: 7))
        let object = try JSONSerialization.jsonObject(with: data) as! [String: Any]
        check(Set(object.keys) == ["version", "sequence", "referenceFrameID", "timestamp", "rotationRate", "attitude", "gravity", "userAcceleration", "referenceFrame", "rotationRateSource", "interfaceOrientation"], "wire contains exactly agreed keys")
        check(object["version"] as? Int == 1 && object["sequence"] as? Int == 7, "integer wire version and sequence")
        check(object["timestamp"] as? Double == 123.5 && object["referenceFrameID"] as? String == frameID.uuidString, "device clock and UUID preserved")
        check(object["referenceFrame"] as? String == "coremotion.xArbitraryZVertical" && object["rotationRateSource"] as? String == "coremotion.deviceMotion.unbiased", "reference and unbiased source are explicit")
        check(object["interfaceOrientation"] as? String == "landscapeRight" && (object["rotationRate"] as? [String: Double]) == ["x": 1, "y": -2.5, "z": 0.125], "raw rad/s axes retained even in landscape")
        let minimalData = try JSONEncoder().encode(MotionFramePayload(sample: sample(1, optional: false), sequence: 1))
        let minimal = try JSONSerialization.jsonObject(with: minimalData) as! [String: Any]
        check(minimal["attitude"] == nil && minimal["gravity"] == nil && minimal["userAcceleration"] == nil, "absent optional values are omitted, not null")
        // Stable cross-language fixture, generated by the production Swift encoder.
        if CommandLine.arguments.count == 2 {
            let fixture = try JSONSerialization.data(withJSONObject: ["contacts": [], "motion": object], options: [.sortedKeys, .prettyPrinted])
            try fixture.write(to: URL(fileURLWithPath: CommandLine.arguments[1]), options: .atomic)
        }
    }

    final class Clock { var now = 100.0 }
    @MainActor static func checkSession() async throws {
        let source = FrameMotionSource(), clock = Clock()
        let motion = MotionInput(source: source, now: { clock.now }, automaticallyPolls: false)
        let session = try await InputRecoveryTests.controller(ready: true, motionInput: motion,
            motionCapability: capability, motionClock: { clock.now })
        session.setMotionOrientation(.landscapeRight)
        check(source.starts == 0, "ready alone cannot bypass foreground gate")
        session.setMotionApplicationActive(true)
        check(source.starts == 1 && motion.isRunning, "negotiated ready foreground session enables passthrough")
        func emit(_ offset: Double, rate: Double) {
            clock.now = 100 + offset
            source.latestReading = sample(clock.now - 0.001, rate: rate).reading
            motion.poll()
        }
        emit(0.02, rate: 1)
        await InputRecoveryTests.until("first transmitted motion") { motionFrames().count == 1 }
        check(payload(motionFrames()[0])["sequence"] as? Int == 1, "first real frame starts at sequence one")
        check(motionFrames()[0].lease == "lease-1" && motionFrames()[0].owner != nil, "motion reuses authenticated owner and lease")
        check((motionFrames()[0].body["contacts"] as? [Any])?.isEmpty == true, "motion-only update carries current empty contacts")
        let reference = payload(motionFrames()[0])["referenceFrameID"] as! String
        await InputRecoveryTests.pause()
        RecoveryProtocol.holdFrames = true
        session.submit([TouchContact(id: 7, phase: 1, x: 0.25, y: 0.5)])
        await InputRecoveryTests.until("touch down held in flight") { !RecoveryProtocol.heldFrames.isEmpty }
        let countBefore = RecoveryProtocol.snapshot().filter { $0.path == "frame" }.count
        emit(0.04, rate: 2); emit(0.06, rate: 3); emit(0.08, rate: 4)
        session.submit([TouchContact(id: 7, phase: 3, x: 0.3, y: 0.5)])
        await InputRecoveryTests.pause()
        check(RecoveryProtocol.snapshot().filter { $0.path == "frame" }.count == countBefore, "sensor updates never create a second in-flight frame")
        RecoveryProtocol.releaseFrames()
        await InputRecoveryTests.until("latest motion after held frame") { motionFrames().count == 2 }
        let newest = motionFrames().last!
        check((payload(newest)["rotationRate"] as? [String: Double])?["x"] == 4, "only newest reading survives control backpressure")
        check((newest.body["contacts"] as? [[String: Any]])?.first?["phase"] as? Int == 3, "queued touch up keeps priority over motion-only frame")
        check(payload(newest)["sequence"] as? Int == 2, "replaced pending readings do not consume sequences")
        await InputRecoveryTests.pause()
        let lifecycle = RecoveryProtocol.snapshot().filter { $0.path == "frame" }.compactMap {
            ($0.body["contacts"] as? [[String: Any]])?.first?["phase"] as? Int
        }
        check(lifecycle == [1, 3], "touch down and up order unchanged")
        RecoveryProtocol.holdFrames = true
        session.releaseTouches()
        await InputRecoveryTests.until("frame held for stale-data check") { !RecoveryProtocol.heldFrames.isEmpty }
        emit(0.10, rate: 5); clock.now = 100.4
        RecoveryProtocol.releaseFrames(); await InputRecoveryTests.pause()
        check(motionFrames().count == 2, "expired pending motion is not sent when HTTP recovers")

        RecoveryProtocol.holdFrames = true; session.releaseTouches()
        await InputRecoveryTests.until("frame held before background") { !RecoveryProtocol.heldFrames.isEmpty }
        emit(0.42, rate: 6)
        session.setMotionApplicationActive(false)
        RecoveryProtocol.releaseFrames(); await InputRecoveryTests.pause()
        check(!motion.isRunning && motionFrames().count == 2, "foreground loss stops capture and clears pending")
        session.setMotionApplicationActive(true); emit(0.44, rate: 7)
        await InputRecoveryTests.until("fresh resumed sensor") { motionFrames().count == 3 }
        check(payload(motionFrames().last!)["referenceFrameID"] as? String != reference, "foreground restart changes attitude reference")
        check(payload(motionFrames().last!)["sequence"] as? Int == 3, "same lease retains sequence after sensor restart")
        await InputRecoveryTests.pause()

        RecoveryProtocol.resumeError = 0; RecoveryProtocol.holdResume = true
        RecoveryProtocol.arm(409); session.releaseTouches()
        await InputRecoveryTests.until("input lease recovery held") { RecoveryProtocol.heldResume != nil }
        check(!motion.isRunning, "input recovery immediately stops sensor")
        emit(0.46, rate: 8)
        RecoveryProtocol.releaseResume()
        RecoveryProtocol.holdResume = false
        await InputRecoveryTests.until("input lease ready again") { session.lease == "resume-1" && session.isReady }
        check(InputRecoveryTests.frames("resume-1").first?.body["motion"] == nil, "new lease confirmation never replays sensor state")
        emit(0.48, rate: 9)
        await InputRecoveryTests.until("new lease sensor data") { motionFrames().last?.lease == "resume-1" }
        check(payload(motionFrames().last!)["sequence"] as? Int == 1, "new input lease restarts sequence")

        await InputRecoveryTests.pause()
        RecoveryProtocol.motionCapability = nil; RecoveryProtocol.arm(409); session.releaseTouches()
        await InputRecoveryTests.until("legacy capability after recovery") { session.lease == "resume-2" && session.isReady }
        check(!motion.isRunning, "recovery capability must be negotiated again")
        let motionCount = motionFrames().count
        emit(0.50, rate: 10); await InputRecoveryTests.pause()
        check(motionFrames().count == motionCount, "old capability cannot leak motion into legacy recovered lease")
        await InputRecoveryTests.end(session)
        check(!motion.isRunning, "disconnect stops collection")

        let legacySource = FrameMotionSource()
        let legacyMotion = MotionInput(source: legacySource, now: { clock.now }, automaticallyPolls: false)
        let legacy = try await InputRecoveryTests.controller(ready: true, motionInput: legacyMotion)
        legacy.setMotionApplicationActive(true)
        legacySource.latestReading = sample(clock.now).reading; legacyMotion.poll()
        legacy.submit([TouchContact(id: 1, phase: 1, x: 0.5, y: 0.5)])
        await InputRecoveryTests.pause()
        check(legacySource.starts == 0 && motionFrames().isEmpty, "legacy host never starts sensor or receives motion key")
        check(InputRecoveryTests.frames("lease-1").allSatisfy { Set($0.body.keys) == ["contacts"] }, "legacy frame schema remains byte-shape compatible")
        await InputRecoveryTests.end(legacy)
    }

    @MainActor static func main() async throws {
        try checkBufferAndWire()
        try await checkSession()
        print("MotionFrame: \(checks) offline checks passed; URLProtocol only, no sockets or sensors.")
    }
}
