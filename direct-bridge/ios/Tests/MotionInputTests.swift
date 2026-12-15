import Foundation

private final class FakeMotionSource: MotionInputSource {
    var isAvailable = true
    var latestReading: MotionReading?
    var starts = 0
    var stops = 0
    var interval: TimeInterval?
    func start(interval: TimeInterval) { starts += 1; self.interval = interval }
    func stop() { stops += 1 }
}

@main
private enum MotionInputTests {
    static var checks = 0
    static func expect(_ value: @autoclosure () -> Bool, _ message: String) {
        checks += 1
        guard value() else { fatalError(message) }
    }

    static func main() {
        let axes = MotionVector3(x: 1, y: 2, z: 3)
        expect(MotionInterfaceOrientation.unknown.screenVector(fromDevice: axes) == nil, "unknown orientation must not guess")
        expect(MotionInterfaceOrientation.portrait.screenVector(fromDevice: axes) == axes, "portrait axes")
        expect(MotionInterfaceOrientation.portraitUpsideDown.screenVector(fromDevice: axes) == MotionVector3(x: -1, y: -2, z: 3), "upside-down axes")
        expect(MotionInterfaceOrientation.landscapeLeft.screenVector(fromDevice: axes) == MotionVector3(x: 2, y: -1, z: 3), "home-button-left: device top points screen-right")
        expect(MotionInterfaceOrientation.landscapeRight.screenVector(fromDevice: axes) == MotionVector3(x: -2, y: 1, z: 3), "home-button-right: device top points screen-left")
        let right = MotionInterfaceOrientation.landscapeRight.screenVector(fromDevice: axes)!
        expect(MotionInterfaceOrientation.landscapeLeft.screenVector(fromDevice: right) == axes, "landscape transforms are inverses")

        var now = 100.0
        let source = FakeMotionSource()
        var samples: [MotionSample] = []
        var resets = 0
        let input = MotionInput(source: source, now: { now }, automaticallyPolls: false)
        input.onSample = { samples.append($0) }
        input.onReset = { resets += 1 }
        expect(!input.isEnabled && !input.isRunning, "default off")
        input.setSessionReady(true)
        input.setApplicationActive(true)
        expect(source.starts == 0, "connection alone must not enable sensor")
        input.setEnabled(true)
        expect(input.isRunning && source.starts == 1, "all gates enable collection")
        expect(abs(source.interval! - 1.0 / 60) < 1e-12, "60Hz requested, not assumed achieved")
        input.setEnabled(true)
        expect(source.starts == 1, "same state does not restart reference")
        let quaternion = MotionQuaternion(x: 0.1, y: 0.2, z: 0.3, w: 0.9)
        let gravity = MotionVector3(x: 0, y: -1, z: 0)
        let acceleration = MotionVector3(x: 0.2, y: 0.1, z: 0)
        func reading(_ time: Double, rate: MotionVector3 = axes) -> MotionReading {
            MotionReading(timestamp: time, rotationRate: rate, attitude: quaternion,
                          gravity: gravity, userAcceleration: acceleration)
        }
        source.latestReading = reading(99.999)
        input.poll()
        expect(samples.isEmpty, "cached reading from before start discarded")
        now = 100.02; source.latestReading = reading(100.01); input.poll()
        expect(samples.count == 1, "fresh reading emitted")
        expect(samples[0].reading == source.latestReading, "entire source reading preserved")
        let firstReference = samples[0].referenceFrameID
        input.poll()
        expect(samples.count == 1, "same hardware sample never emitted twice")
        source.latestReading = reading(100.005); input.poll()
        expect(samples.count == 1, "out-of-order timestamp discarded")
        now = 100.2; source.latestReading = reading(100.02); input.poll()
        expect(samples.count == 1, "stale latest sample discarded")
        source.latestReading = reading(100.21); input.poll()
        expect(samples.count == 1, "future timestamp discarded")
        source.latestReading = reading(.nan); input.poll()
        expect(samples.count == 1, "nonfinite timestamp discarded")
        source.latestReading = reading(100.19, rate: MotionVector3(x: .infinity, y: 0, z: 0)); input.poll()
        expect(samples.count == 1, "nonfinite angular velocity discarded")
        source.latestReading = MotionReading(timestamp: 100.19, rotationRate: axes,
                                            attitude: MotionQuaternion(x: 0, y: 0, z: 0, w: .nan))
        input.poll()
        expect(samples.count == 1, "nonfinite optional attitude discarded")
        source.latestReading = MotionReading(timestamp: 100.19, rotationRate: axes,
                                            gravity: MotionVector3(x: .nan, y: 0, z: 0))
        input.poll()
        expect(samples.count == 1, "nonfinite optional gravity discarded")

        input.setOrientation(.landscapeLeft)
        expect(resets == 1 && source.starts == 1, "orientation clears pending transport without restarting raw reference")
        source.latestReading = reading(100.19); input.poll()
        expect(samples.count == 1, "old sample cannot be labeled with new orientation")
        now = 100.22; source.latestReading = reading(100.21); input.poll()
        expect(samples.count == 2, "fresh post-rotation reading emitted")
        expect(samples.last!.reading.rotationRate == axes && samples.last!.reading.attitude == quaternion,
               "default data stays in unmodified device coordinates after landscape change")
        expect(samples.last!.interfaceOrientation == .landscapeLeft, "orientation is metadata only")
        expect(samples.last!.referenceFrameID == firstReference, "orientation does not fabricate new attitude reference")

        input.setApplicationActive(false)
        expect(!input.isRunning && source.stops == 1 && resets == 2, "resign-active stops and clears pending")
        now = 100.24; source.latestReading = reading(100.23); input.poll()
        expect(samples.count == 2, "stopped source cannot deliver")
        input.setApplicationActive(true)
        expect(input.isRunning && source.starts == 2, "active resumes only with all other gates")
        input.poll()
        expect(samples.count == 2, "pre-resume cached sample discarded")
        now = 100.26; source.latestReading = reading(100.25); input.poll()
        expect(samples.last!.referenceFrameID != firstReference, "restart marks fresh attitude reference")
        input.setSessionReady(false)
        expect(!input.isRunning && source.stops == 2, "lease recovery pauses sensor")
        input.setSessionReady(true)
        expect(input.isRunning && source.starts == 3, "new ready lease resumes")
        input.disconnect()
        expect(!input.isRunning && !input.isSessionReady && source.stops == 3, "disconnect revokes sensor readiness")
        input.setEnabled(true)
        expect(source.starts == 3, "enable cannot bypass disconnected gate")
        input.setSessionReady(true)
        input.setEnabled(false)
        expect(!input.isRunning && source.stops == 4, "user switch stops sensor")
        input.setApplicationActive(false); input.setApplicationActive(true)
        expect(source.starts == 4, "foreground cannot bypass user opt-out")

        let unavailable = FakeMotionSource(); unavailable.isAvailable = false
        let disabled = MotionInput(source: unavailable, now: { now }, automaticallyPolls: false)
        disabled.setEnabled(true); disabled.setSessionReady(true); disabled.setApplicationActive(true)
        expect(!disabled.isAvailable && !disabled.isRunning && unavailable.starts == 0, "missing sensor is a normal unavailable state")
        var owned: MotionInput? = MotionInput(source: source, now: { now }, automaticallyPolls: false)
        owned!.setEnabled(true); owned!.setSessionReady(true); owned!.setApplicationActive(true)
        let stopsBeforeDeinit = source.stops
        owned = nil
        expect(source.stops == stopsBeforeDeinit + 1, "deinit stops owned active sensor")
        print("MotionInput: \(checks) offline checks passed; no sensor, socket, GUI, or game was used.")
    }
}
