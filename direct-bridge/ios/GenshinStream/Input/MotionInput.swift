import Foundation
#if os(iOS)
import CoreMotion
#endif

struct MotionVector3: Equatable, Codable {
    let x: Double
    let y: Double
    let z: Double
    var isFinite: Bool { x.isFinite && y.isFinite && z.isFinite }
}

struct MotionQuaternion: Equatable, Codable {
    let x: Double
    let y: Double
    let z: Double
    let w: Double
    var isFinite: Bool { x.isFinite && y.isFinite && z.isFinite && w.isFinite }
}

/// Names match UIInterfaceOrientation, not UIDeviceOrientation. Vector conversion
/// is optional: the emitted sample always preserves Core Motion's device axes.
enum MotionInterfaceOrientation: String, Codable {
    case unknown, portrait, portraitUpsideDown, landscapeLeft, landscapeRight

    /// Right-handed screen axes: +x right, +y up, +z out of the display.
    /// Apple's UIInterfaceOrientation documentation defines landscapeLeft as
    /// the home-button/bottom edge on the left; landscapeRight is the reverse.
    func screenVector(fromDevice value: MotionVector3) -> MotionVector3? {
        switch self {
        case .unknown: return nil
        case .portrait: return value
        case .portraitUpsideDown: return MotionVector3(x: -value.x, y: -value.y, z: value.z)
        case .landscapeLeft: return MotionVector3(x: value.y, y: -value.x, z: value.z)
        case .landscapeRight: return MotionVector3(x: -value.y, y: value.x, z: value.z)
        }
    }
}

/// One coherent CMDeviceMotion reading; no Euler conversion, screen correction,
/// integration, dead zone, sensitivity, or game input mapping is applied here.
struct MotionReading: Equatable {
    /// Seconds since the iPhone booted. Never subtract a Mac clock from this value.
    let timestamp: TimeInterval
    /// Bias-corrected angular velocity in rad/s, original right-handed device axes:
    /// portrait +x right, +y toward the top, +z out of the display.
    let rotationRate: MotionVector3
    /// Unmodified CMAttitude.quaternion in the xArbitraryZVertical reference frame.
    let attitude: MotionQuaternion?
    /// Original device axes, in g (not m/s²).
    let gravity: MotionVector3?
    let userAcceleration: MotionVector3?

    init(timestamp: TimeInterval, rotationRate: MotionVector3,
         attitude: MotionQuaternion? = nil, gravity: MotionVector3? = nil,
         userAcceleration: MotionVector3? = nil) {
        self.timestamp = timestamp; self.rotationRate = rotationRate
        self.attitude = attitude; self.gravity = gravity; self.userAcceleration = userAcceleration
    }

    var isFinite: Bool {
        timestamp.isFinite && timestamp >= 0 && rotationRate.isFinite &&
        (attitude?.isFinite ?? true) && (gravity?.isFinite ?? true) &&
        (userAcceleration?.isFinite ?? true)
    }
}

/// Local interface only. The authenticated transport owns wire format/versioning.
struct MotionSample: Equatable {
    let reading: MotionReading
    /// Changes whenever collection restarts; an attitude reference may also reset.
    let referenceFrameID: UUID
    let interfaceOrientation: MotionInterfaceOrientation
    static let attitudeReferenceFrame = "coremotion.xArbitraryZVertical"
    static let rotationRateSource = "coremotion.deviceMotion.unbiased"
}

protocol MotionInputSource: AnyObject {
    var isAvailable: Bool { get }
    var latestReading: MotionReading? { get }
    func start(interval: TimeInterval)
    func stop()
}

/// Main-thread owner. Start only when the user opts in AND the current input
/// lease is ready AND the app is active. The caller must update these gates when
/// readiness, foreground state, or connection changes, including lease recovery.
///
/// Pulls one latest reading per timer tick instead of queuing sensor callbacks.
/// onSample must synchronously replace a single pending transport sample; it must
/// never append every reading to the lossless touch lifecycle queue.
final class MotionInput {
    var onSample: ((MotionSample) -> Void)?
    /// Clear the transport's pending motion here. Called on stop and orientation
    /// changes; there is no synthetic zero-rotation "sensor reading" on shutdown.
    var onReset: (() -> Void)?
    private(set) var isEnabled = false
    private(set) var isSessionReady = false
    private(set) var isApplicationActive = false
    private(set) var isRunning = false
    private(set) var orientation = MotionInterfaceOrientation.unknown
    var isAvailable: Bool { source.isAvailable }

    private let source: MotionInputSource
    private let now: () -> TimeInterval
    private let automaticallyPolls: Bool
    private let interval: TimeInterval
    private let maximumSampleAge: TimeInterval
    private var timer: Timer?
    private var referenceFrameID = UUID()
    private var acceptedAfter: TimeInterval = .infinity
    private var lastTimestamp: TimeInterval = -.infinity

    init(source: MotionInputSource, frequency: Double = 60,
         maximumSampleAge: TimeInterval = 0.1,
         now: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
         automaticallyPolls: Bool = true) {
        precondition(frequency.isFinite && (1...100).contains(frequency))
        precondition(maximumSampleAge.isFinite && maximumSampleAge > 0)
        self.source = source; self.now = now; self.automaticallyPolls = automaticallyPolls
        self.interval = 1 / frequency; self.maximumSampleAge = maximumSampleAge
    }

    #if os(iOS)
    convenience init() { self.init(source: CoreMotionInputSource()) }
    #endif

    deinit { timer?.invalidate(); if isRunning { source.stop() } }

    func setEnabled(_ enabled: Bool) {
        requireMainThread(); isEnabled = enabled; reconcile()
    }
    func setSessionReady(_ ready: Bool) {
        requireMainThread(); isSessionReady = ready; reconcile()
    }
    func setApplicationActive(_ active: Bool) {
        requireMainThread(); isApplicationActive = active; reconcile()
    }
    func setOrientation(_ orientation: MotionInterfaceOrientation) {
        requireMainThread()
        guard self.orientation != orientation else { return }
        self.orientation = orientation
        // Do not relabel an old sample with a newly selected interface orientation.
        acceptedAfter = now(); onReset?()
    }
    /// Explicit teardown revokes readiness; a later enable alone cannot restart.
    func disconnect() {
        requireMainThread(); isSessionReady = false; reconcile()
    }

    /// Public for deterministic offline checks and clients with their own cadence.
    func poll() {
        requireMainThread()
        guard isRunning, let reading = source.latestReading, reading.isFinite else { return }
        let age = now() - reading.timestamp
        guard reading.timestamp > acceptedAfter, reading.timestamp > lastTimestamp,
              age >= 0, age <= maximumSampleAge else { return }
        lastTimestamp = reading.timestamp
        onSample?(MotionSample(reading: reading, referenceFrameID: referenceFrameID,
                               interfaceOrientation: orientation))
    }

    private func reconcile() {
        let shouldRun = isEnabled && isSessionReady && isApplicationActive && source.isAvailable
        guard shouldRun != isRunning else { return }
        if shouldRun {
            acceptedAfter = now(); lastTimestamp = -.infinity; referenceFrameID = UUID()
            source.start(interval: interval); isRunning = true
            if automaticallyPolls {
                let timer = Timer(timeInterval: interval, repeats: true) { [weak self] _ in self?.poll() }
                self.timer = timer
                RunLoop.main.add(timer, forMode: .common)
            }
        } else {
            timer?.invalidate(); timer = nil
            source.stop(); isRunning = false
            acceptedAfter = .infinity; lastTimestamp = -.infinity
            onReset?()
        }
    }

    private func requireMainThread() { precondition(Thread.isMainThread) }
}

#if os(iOS)
private final class CoreMotionInputSource: MotionInputSource {
    private let manager = CMMotionManager()
    var isAvailable: Bool { manager.isDeviceMotionAvailable }
    var latestReading: MotionReading? {
        guard let motion = manager.deviceMotion else { return nil }
        let rate = motion.rotationRate, q = motion.attitude.quaternion
        let gravity = motion.gravity, acceleration = motion.userAcceleration
        return MotionReading(timestamp: motion.timestamp,
            rotationRate: MotionVector3(x: rate.x, y: rate.y, z: rate.z),
            attitude: MotionQuaternion(x: q.x, y: q.y, z: q.z, w: q.w),
            gravity: MotionVector3(x: gravity.x, y: gravity.y, z: gravity.z),
            userAcceleration: MotionVector3(x: acceleration.x, y: acceleration.y, z: acceleration.z))
    }
    func start(interval: TimeInterval) {
        manager.deviceMotionUpdateInterval = interval
        manager.showsDeviceMovementDisplay = false
        manager.startDeviceMotionUpdates(using: .xArbitraryZVertical)
    }
    func stop() { manager.stopDeviceMotionUpdates() }
}
#endif
