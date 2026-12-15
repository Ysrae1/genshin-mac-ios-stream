import Foundation

/// Source PTS and local host time stay in separate domains. Never estimates network latency.
struct PlaybackTimeline {
    // Initial target and forward-correction threshold, not guaranteed bounds.
    static let prerollSeconds = 0.030
    static let maximumLeadSeconds = prerollSeconds * 2
    private var requestedSourceTime: Double?
    private var requestedHostTime: Double = 0

    private var stableSince: Double?
    private var previousHost: Double?
    private var minimumHeadroom = Double.infinity
    // 80 ms is the pre-P2 hard correction threshold. Keep stale-start recovery.
    private let guardModerateLead: Bool
    private var sawAudioClock = false
    private let reversible: Bool
    private var previousSource: Double?
    private var holdUntil = -Double.infinity
    private(set) var advance = 0.0
    init(guardModerateLead: Bool = false, reversible: Bool = false) {
        self.guardModerateLead = guardModerateLead || reversible
        self.reversible = reversible
    }
    private(set) var lastAdvanceWasGuarded = false

    mutating func reset() { self = Self(guardModerateLead: guardModerateLead, reversible: reversible) }

    // AVSampleBufferRenderSynchronizer applies timebase changes asynchronously.
    // Include the latest requested anchor so a receive burst cannot reapply an old correction.
    func effectiveTime(observed: Double, hostTime: Double) -> Double {
        let requested = requestedSourceTime.map { $0 + max(0, hostTime - requestedHostTime) }
        return max(observed.isFinite ? observed : 0, requested ?? 0)
    }

    mutating func anchor(sourceTime: Double, hostTime: Double) {
        requestedSourceTime = sourceTime
        requestedHostTime = hostTime
    }

    mutating func correction(for sourceTime: Double, observed: Double, hostTime: Double,
                             audioTime: Double? = nil) -> Double? {
        lastAdvanceWasGuarded = false
        let now = effectiveTime(observed: observed, hostTime: hostTime)
        let lead = sourceTime - now
        let elapsed = hostTime - (previousHost ?? hostTime)
        let interval = sourceTime - (previousSource ?? sourceTime)
        previousSource = sourceTime
        if let previousHost, hostTime - previousHost > 0.050 || hostTime < previousHost {
            stableSince = nil
        }
        previousHost = hostTime
        let target: Double
        // A missing clock sample must not itself trigger a large forward jump.
        // Until audio has started, preserve the original first-frame recovery.
        if audioTime?.isFinite == true && observed.isFinite { sawAudioClock = true }
        let threshold = guardModerateLead && sawAudioClock ? 0.080 : Self.maximumLeadSeconds
        if lead > threshold {
            advance = 0
            target = max(0, sourceTime - Self.prerollSeconds)
        } else if reversible {
            // Borrow slack only on display samples. A long source gap with a
            // matching arrival gap (static scene) isn't delivery jitter.
            if elapsed - interval > 1.0 / 60 || lead < advance {
                holdUntil = hostTime + 30
            }
            let slack = min(lead - 2.0 / 60, (audioTime ?? now) - now - 0.010)
            let eligible = hostTime >= holdUntil && observed.isFinite &&
                audioTime?.isFinite == true && slack > 0 && interval > 0
            if !eligible { stableSince = nil }
            if eligible && stableSince == nil { stableSince = hostTime }
            // Limit changes to 1% of source cadence. Never borrow more than
            // 30 ms, or accumulate a correction across a long pause.
            let step = min(max(interval, 0), 0.050) * 0.01
            if !eligible {
                advance = max(0, advance - step)
            } else if hostTime - (stableSince ?? hostTime) >= 1 {
                let goal = min(0.030, slack)
                advance += max(-step, min(step, goal - advance))
            }
            return nil
        } else {
            // Optional catch-up only. Require sustained slack on BOTH clocks.
            // Leave two 60 Hz refresh intervals for delivery/decode jitter.
            let slack = min(lead - 2.0 / 60, (audioTime ?? now) - now - 0.010)
            guard observed.isFinite, let audioTime, audioTime.isFinite, slack >= 0.004 else {
                stableSince = nil
                return nil
            }
            if stableSince == nil { stableSince = hostTime; minimumHeadroom = slack }
            minimumHeadroom = min(minimumHeadroom, slack)
            guard hostTime - (stableSince ?? hostTime) >= 1 else { return nil }
            target = now + min(0.008, minimumHeadroom)
            lastAdvanceWasGuarded = true
        }
        stableSince = nil
        anchor(sourceTime: target, hostTime: hostTime)
        return target
    }
}
