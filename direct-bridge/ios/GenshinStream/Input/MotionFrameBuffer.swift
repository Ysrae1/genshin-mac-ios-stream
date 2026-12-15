import Foundation

/// Only this explicitly negotiated schema may add a motion key to /frame.
struct MotionCapability: Decodable {
    let version: Int
    let input: String
    let game_delivery: Bool

    static func accepts(_ sessionReply: [String: Any]) -> Bool {
        guard let capabilities = sessionReply["capabilities"] as? [String: Any],
              let motion = capabilities["motion"] as? [String: Any],
              let data = try? JSONSerialization.data(withJSONObject: motion),
              let value = try? JSONDecoder().decode(Self.self, from: data) else { return false }
        // game_delivery describes the receiver; either Bool value uses this wire.
        return value.version == 1 && value.input == "frame"
    }
}

struct MotionFramePayload: Encodable {
    let version = 1
    let sequence: UInt64
    let referenceFrameID: String
    let timestamp: TimeInterval
    let rotationRate: MotionVector3
    let attitude: MotionQuaternion?
    let gravity: MotionVector3?
    let userAcceleration: MotionVector3?
    let referenceFrame = MotionSample.attitudeReferenceFrame
    let rotationRateSource = MotionSample.rotationRateSource
    let interfaceOrientation: MotionInterfaceOrientation

    init(sample: MotionSample, sequence: UInt64) {
        self.sequence = sequence; referenceFrameID = sample.referenceFrameID.uuidString
        timestamp = sample.reading.timestamp; rotationRate = sample.reading.rotationRate
        attitude = sample.reading.attitude; gravity = sample.reading.gravity
        userAcceleration = sample.reading.userAcceleration
        interfaceOrientation = sample.interfaceOrientation
    }
}

/// A single replaceable value, separate from the ordered touch lifecycle queue.
struct MotionFrameBuffer {
    static let maximumSequence: UInt64 = 9_007_199_254_740_991
    static let minimumSendInterval: TimeInterval = 1.0 / 60
    static let maximumSampleAge: TimeInterval = 0.1
    private(set) var pending: MotionSample?
    private(set) var sequence: UInt64 = 0
    private var lastSentAt: TimeInterval = -.infinity

    mutating func replace(_ sample: MotionSample) { pending = sample }
    mutating func clear() { pending = nil }
    mutating func resetLease() { self = Self() }

    mutating func canSend(at now: TimeInterval) -> Bool {
        guard let sample = pending else { return false }
        let age = now - sample.reading.timestamp
        guard sample.reading.isFinite, age >= 0, age <= Self.maximumSampleAge else {
            pending = nil; return false
        }
        return sequence < Self.maximumSequence && now - lastSentAt >= Self.minimumSendInterval
    }

    mutating func take(at now: TimeInterval) -> MotionFramePayload? {
        guard canSend(at: now), let sample = pending else { return nil }
        pending = nil; sequence += 1; lastSentAt = now
        return MotionFramePayload(sample: sample, sequence: sequence)
    }
}
