import AVFoundation
import QuartzCore

/// Serial stream delegate queue owns this object. Video renderer supports background enqueue on iOS 17+.
final class NativeMedia {
    let renderer: AVSampleBufferVideoRenderer
    private weak var videoLayer: AVSampleBufferDisplayLayer?
    private var displayingPQ = false
    private var local: LocalPQRenderer?
    private let exposureLock = NSLock()
    private var localEV = 0
    private var localFailed = false
    var onExposureFailure: (() -> Void)?
    func setLocalExposure(_ value: Int) {
        exposureLock.lock(); defer { exposureLock.unlock() }
        localEV = value
    }
    private func rejectLocalExposure() {
        exposureLock.lock()
        let notify = !localFailed
        localFailed = true
        exposureLock.unlock()
        if notify { onExposureFailure?() }
    }
    private let audio: StreamAudio
    private let diagnostics: ClientDiagnostics
    private var previousAudioEndUs: UInt64?
    private var previousAudioArrivalUptime: Double?
    private var videoPacketsSincePreviousAudio = 0
    private let synchronizer = AVSampleBufferRenderSynchronizer()
    #if P2_JITTER
    private var timeline = PlaybackTimeline(reversible: true)
    #elseif P2_AUDIO_GUARD
    private var timeline = PlaybackTimeline(guardModerateLead: true)
    #else
    private var timeline = PlaybackTimeline()
    #endif
    private var timelineStarted = false
    private var backpressuredFrames = 0
    private var parameterSets: [Data]?
    private var hevc = false
    private var format: CMVideoFormatDescription?
    private var awaitingIDR = true
    private var size = CGSize.zero
    private var latestVideoTime: UInt64 = 0
    private(set) var videoFrames = 0
    var onVideo: ((CGSize) -> Void)?
    var onAudioError: (() -> Void)?
    private var audioFailed = false
    private var previousVideoSourceUs: UInt64?
    private var previousVideoArrivalUptime: Double?
    private var videoMetricsBaseline: (total: Int, dropped: Int, corrupted: Int)?
    private var lastVideoMetricsUptime: Double = 0
    private let metricsLock = NSLock()
    private var videoMetricsPending = false

    init(layer: AVSampleBufferDisplayLayer, diagnostics: ClientDiagnostics) {
        self.diagnostics = diagnostics
        videoLayer = layer
        audio = StreamAudio(diagnostics: diagnostics)
        renderer = layer.sampleBufferRenderer
        synchronizer.addRenderer(renderer)
        synchronizer.delaysRateChangeUntilHasSufficientMediaData = false
    }
    func prepareAudio() {
        guard !audioFailed else { return }
        do { try audio.prepare() } catch { failAudio() }
    }
    private func resetVideo() {
        local?.invalidate(); local = nil
        diagnostics.count("video_timeline_resets")
        // A flush invalidates decoder references: resume only from a complete IDR.
        renderer.flush()
        awaitingIDR = true
        backpressuredFrames = 0
        synchronizer.setRate(0, time: .invalid)
        timelineStarted = false
        timeline.reset()
    }
    func consume(_ packet: StreamPacket) throws {
        if packet.kind == .audio {
            let arrivalUptime = ProcessInfo.processInfo.systemUptime
            let observation = AudioArrivalObservation(
                uptimeSeconds: arrivalUptime,
                sourceTimestampMicroseconds: packet.timestampMicroseconds,
                sourceGapMicroseconds: previousAudioEndUs.map { Double(packet.timestampMicroseconds) - Double($0) },
                intervalSeconds: previousAudioArrivalUptime.map { arrivalUptime - $0 },
                videoPacketsSincePreviousAudio: videoPacketsSincePreviousAudio,
                latestVideoSourceMicroseconds: latestVideoTime,
                packetFrames: packet.payload.count / 8)
            previousAudioArrivalUptime = arrivalUptime
            videoPacketsSincePreviousAudio = 0
            diagnostics.count("audio_received_packets")
            if let end = previousAudioEndUs {
                let gap = Double(packet.timestampMicroseconds) - Double(end)
                if gap > 1000 {
                    diagnostics.observe("audio_source_gap_ms", gap / 1000)
                    diagnostics.recordAudioEvent(.sourceGap, fields: observation.fields)
                }
                else if gap < -1000 { diagnostics.count("audio_source_reordered_packets") }
            }
            previousAudioEndUs = packet.timestampMicroseconds + UInt64(packet.payload.count / 8) * 1_000_000 / 48_000
            guard !audioFailed else { diagnostics.count("audio_drop_failed_packets"); return }
            // Keep the previously verified AVAudioEngine path independent of video clock corrections.
            if latestVideoTime > packet.timestampMicroseconds + 250_000 {
                audio.invalidateReference()
                diagnostics.count("audio_drop_behind_video_packets"); return
            }
            do { try audio.enqueue(packet, observation: observation) } catch { failAudio() }
            return
        }
        // All differences stay within their own clock domain. Batched packets can
        // have near-zero arrival intervals; this is not a pure network measurement.
        let videoArrivalUptime = ProcessInfo.processInfo.systemUptime
        if let previous = previousVideoArrivalUptime {
            let interval = (videoArrivalUptime - previous) * 1000
            diagnostics.observe("video_arrival_interval_ms", interval)
            if interval > 50 { diagnostics.count("video_arrival_intervals_over_50ms") }
        }
        if let previous = previousVideoSourceUs {
            if packet.timestampMicroseconds >= previous {
                let interval = Double(packet.timestampMicroseconds - previous) / 1000
                diagnostics.observe("video_source_interval_ms", interval)
                if interval > 50 { diagnostics.count("video_source_intervals_over_50ms") }
            } else { diagnostics.count("video_source_reordered_packets") }
        }
        previousVideoSourceUs = packet.timestampMicroseconds
        previousVideoArrivalUptime = videoArrivalUptime
        videoPacketsSincePreviousAudio += 1
        diagnostics.receivedVideo(hevc: packet.isHEVC, width: packet.a, height: packet.b, bytes: packet.payload.count)
        let access = try VideoAccessUnit(packet)
        let idr = access.idr
        if let sets = access.parameterSets, idr, hevc != access.hevc || parameterSets != sets {
            let replacement = try makeFormat(sets, hevc: access.hevc)
            diagnostics.count("video_format_changes")
            resetVideo()
            hevc = access.hevc
            parameterSets = sets
            format = replacement
            diagnostics.gauge("video_codec_hevc", hevc ? 1 : 0)
            let hdr = Self.isMain10PQ(replacement)
            diagnostics.gauge("video_hdr_pq", hdr ? 1 : 0)
            diagnostics.setReceivedHDR(hdr)
            updateDynamicRange(hdr)
        }
        guard let format, hevc == access.hevc, !awaitingIDR || idr else {
            diagnostics.count("video_wait_idr_drops"); return
        }
        exposureLock.lock()
        let ev = localFailed ? 0 : localEV
        exposureLock.unlock()
        if idr {
            if ev != 0 && !displayingPQ { rejectLocalExposure() }
            let wantsLocal = displayingPQ && ev != 0
            if wantsLocal != (local != nil) {
                local?.invalidate(); local = nil
                renderer.flush()
                if wantsLocal {
                    do {
                        local = try LocalPQRenderer(format: format, display: renderer,
                            diagnostics: diagnostics) { [weak self] in self?.rejectLocalExposure() }
                    } catch { rejectLocalExposure() }
                }
            }
        }
        guard renderer.status != .failed else { throw MediaError.videoDecoder }
        // Apple permits enqueue while readiness is false. A short burst is normal,
        // not a decoder failure; bound it to six frames before flushing the GOP.
        // Never drop one reference frame and continue decoding its dependents.
        if renderer.isReadyForMoreMediaData { backpressuredFrames = 0 }
        else { backpressuredFrames += 1; diagnostics.count("video_backpressured_frames") }
        if backpressuredFrames > 6 {
            diagnostics.count("video_backpressure_resets")
            resetVideo()
            guard idr else { return }
        }
        let sample = try makeSample(AnnexB.avcc(access.samples), format: format, timestamp: packet.timestampMicroseconds, idr: idr)
        if timelineStarted {
            let sourceTime = CMTimeGetSeconds(CMSampleBufferGetPresentationTimeStamp(sample))
            let observed = CMTimeGetSeconds(synchronizer.currentTime())
            let hostTime = CMClockGetTime(CMClockGetHostTimeClock())
            let hostSeconds = CMTimeGetSeconds(hostTime)
            diagnostics.observe("video_pts_ahead_of_timeline_ms", (sourceTime - observed) * 1000)
            if sourceTime < observed {
                diagnostics.count("video_arrived_past_playhead_frames")
                diagnostics.observe("video_arrival_lateness_ms", (observed - sourceTime) * 1000)
            }
            let before = timeline.effectiveTime(observed: observed, hostTime: hostSeconds)
            let audioPTS = audio.estimatedOutputPTS(at: hostSeconds)
            if let audioPTS, observed.isFinite {
                // Estimate on the common source timeline, not acoustic/display latency.
                diagnostics.observe("audio_estimated_output_minus_video_clock_ms", (audioPTS - observed) * 1000)
            }
            #if P2_ADAPTIVE || P2_AUDIO_GUARD || P2_JITTER
            let reference = audioPTS
            #else
            let reference: Double? = nil
            #endif
            if let target = timeline.correction(for: sourceTime, observed: observed, hostTime: hostSeconds,
                                                audioTime: reference) {
                if timeline.lastAdvanceWasGuarded {
                    diagnostics.count("video_audio_guarded_advances")
                }
                // An old first frame must not permanently anchor playback behind live media.
                // Move presentation time forward, retaining every encoded reference frame.
                // Never flush the decoder or mark dependent P frames DisplayImmediately.
                synchronizer.setRate(1, time: CMTime(seconds: target, preferredTimescale: 1_000_000), atHostTime: hostTime)
                diagnostics.count("video_live_edge_corrections")
                diagnostics.observe("video_live_edge_advance_ms", (target - before) * 1000)
            }
            #if P2_JITTER
            // This CMSampleBuffer belongs only to the display renderer. Recording
            // receives the untouched StreamPacket and original capture timestamps.
            if timeline.advance > 0 {
                let output = CMTime(seconds: sourceTime - timeline.advance, preferredTimescale: 1_000_000)
                if CMSampleBufferSetOutputPresentationTimeStamp(sample, newValue: output) != noErr {
                    diagnostics.count("video_output_pts_rejected")
                }
            }
            let outputPTS = CMTimeGetSeconds(CMSampleBufferGetOutputPresentationTimeStamp(sample))
            if outputPTS < observed { diagnostics.count("video_display_deadline_passed_frames") }
            if let audioPTS, observed.isFinite {
                diagnostics.observe("audio_minus_display_estimate_ms", (audioPTS - observed - (sourceTime - outputPTS)) * 1000)
            }
            diagnostics.observe("video_display_advance_ms", (sourceTime - outputPTS) * 1000)
            diagnostics.observe("video_display_lead_ms", (outputPTS - observed) * 1000)
            #endif
            diagnostics.observe("video_pts_ahead_of_requested_timeline_ms",
                (sourceTime - timeline.effectiveTime(observed: observed, hostTime: hostSeconds)) * 1000)
        }
        let enqueuedAt = ProcessInfo.processInfo.systemUptime
        if let local { local.decode(sample, ev: ev) }
        else { renderer.enqueue(sample) }
        diagnostics.observe("video_renderer_enqueue_ms", (ProcessInfo.processInfo.systemUptime - enqueuedAt) * 1000)
        sampleVideoPerformance()
        if !timelineStarted {
            // Preserve source cadence across network bursts. DisplayImmediately
            // would replace queued frames regardless of their source timestamps.
            let hostNow = CMClockGetTime(CMClockGetHostTimeClock())
            let hostStart = CMTimeAdd(hostNow, CMTime(seconds: PlaybackTimeline.prerollSeconds, preferredTimescale: 1_000_000))
            synchronizer.setRate(1, time: CMSampleBufferGetPresentationTimeStamp(sample), atHostTime: hostStart)
            timeline.anchor(sourceTime: CMTimeGetSeconds(CMSampleBufferGetPresentationTimeStamp(sample)) - PlaybackTimeline.prerollSeconds,
                            hostTime: CMTimeGetSeconds(hostNow))
            timelineStarted = true
        }
        awaitingIDR = false
        latestVideoTime = packet.timestampMicroseconds
        videoFrames += 1
        let dimensions = CMVideoFormatDescriptionGetDimensions(format)
        guard dimensions.width > 0, dimensions.height > 0,
              UInt32(dimensions.width) == packet.a, UInt32(dimensions.height) == packet.b else { throw StreamProtocolError.invalidVideo }
        let next = CGSize(width: Int(packet.a), height: Int(packet.b))
        size = next
        onVideo?(next)
    }
    func stop() {
        local?.invalidate(); local = nil
        updateDynamicRange(false)
        audio.stop()
        synchronizer.setRate(0, time: .invalid)
        renderer.flush(removingDisplayedImage: true, completionHandler: nil)
        synchronizer.removeRenderer(renderer, at: .invalid, completionHandler: nil)
    }
    private func failAudio() {
        audioFailed = true
        diagnostics.count("audio_playback_failures")
        audio.stop()
        onAudioError?()
    }
    private func sampleVideoPerformance() {
        guard #available(iOS 17.4, macCatalyst 17.4, *) else { return }
        let now = ProcessInfo.processInfo.systemUptime
        guard now - lastVideoMetricsUptime >= 2 else { return }
        metricsLock.lock()
        guard !videoMetricsPending else { metricsLock.unlock(); return }
        videoMetricsPending = true
        metricsLock.unlock()
        lastVideoMetricsUptime = now
        let generation = diagnostics.videoTotals().generation
        renderer.loadVideoPerformanceMetrics { [self] metrics in
            defer { metricsLock.lock(); videoMetricsPending = false; metricsLock.unlock() }
            guard let metrics else { diagnostics.count("video_renderer_metrics_unavailable"); return }
            let metricsUptime = ProcessInfo.processInfo.systemUptime
            // The display layer survives reconnects, so absolute renderer counters
            // must not be divided by this NativeMedia session's received count.
            // This baseline intentionally excludes frames before the first callback.
            let current = (total: metrics.totalNumberOfFrames,
                           dropped: metrics.numberOfDroppedFrames,
                           corrupted: metrics.numberOfCorruptedFrames)
            if let baseline = videoMetricsBaseline,
               current.total < baseline.total || current.dropped < baseline.dropped || current.corrupted < baseline.corrupted {
                videoMetricsBaseline = nil
                diagnostics.count("video_renderer_metrics_counter_discontinuities")
            }
            if videoMetricsBaseline == nil {
                videoMetricsBaseline = current
                diagnostics.gauge("video_renderer_baseline_uptime_s", metricsUptime)
            }
            if let baseline = videoMetricsBaseline {
                diagnostics.gauge("video_renderer_since_baseline_total_frames", Double(current.total - baseline.total))
                diagnostics.gauge("video_renderer_since_baseline_dropped_frames", Double(current.dropped - baseline.dropped))
                diagnostics.gauge("video_renderer_since_baseline_corrupted_frames", Double(current.corrupted - baseline.corrupted))
            }
            diagnostics.recordRenderer(.init(time: metricsUptime, total: current.total, dropped: current.dropped,
                delayMS: metrics.totalAccumulatedFrameDelay * 1000), generation: generation)
            diagnostics.gauge("video_renderer_metrics_uptime_s", metricsUptime)
            diagnostics.gauge("video_renderer_total_frames", Double(metrics.totalNumberOfFrames))
            diagnostics.gauge("video_renderer_dropped_frames", Double(metrics.numberOfDroppedFrames))
            diagnostics.gauge("video_renderer_corrupted_frames", Double(metrics.numberOfCorruptedFrames))
            diagnostics.gauge("video_renderer_optimized_compositing_frames", Double(metrics.numberOfFramesDisplayedUsingOptimizedCompositing))
            diagnostics.gauge("video_renderer_accumulated_frame_delay_ms", metrics.totalAccumulatedFrameDelay * 1000)
            diagnostics.count("video_renderer_metrics_snapshots")
        }
    }
    // GSH1 carries either SDR or HDR. Trust the received VUI and HEVC config,
    // never the requested mode. CoreMedia can omit BitsPerComponent, so also
    // check the profile and both bitDepthMinus8 fields of the hvcC record.
    static func isMain10PQ(_ format: CMVideoFormatDescription) -> Bool {
        func field(_ key: CFString) -> Any? {
            CMFormatDescriptionGetExtension(format, extensionKey: key)
        }
        guard CMFormatDescriptionGetMediaSubType(format) == kCMVideoCodecType_HEVC,
              field(kCMFormatDescriptionExtension_ColorPrimaries) as? String == kCMFormatDescriptionColorPrimaries_ITU_R_2020 as String,
              field(kCMFormatDescriptionExtension_TransferFunction) as? String == kCMFormatDescriptionTransferFunction_SMPTE_ST_2084_PQ as String,
              field(kCMFormatDescriptionExtension_YCbCrMatrix) as? String == kCMFormatDescriptionYCbCrMatrix_ITU_R_2020 as String,
              let atoms = field(kCMFormatDescriptionExtension_SampleDescriptionExtensionAtoms) as? [String: Any],
              let config = atoms["hvcC"] as? Data, config.count >= 23,
              config[0] == 1, config[1] & 0x1f == 2,
              config[17] & 7 == 2, config[18] & 7 == 2 else { return false }
        if let bits = field(kCMFormatDescriptionExtension_BitsPerComponent) as? NSNumber {
            return bits.intValue == 10
        }
        return true
    }
    private func updateDynamicRange(_ hdr: Bool) {
        guard displayingPQ != hdr else { return }
        displayingPQ = hdr
        DispatchQueue.main.async { [weak layer = videoLayer] in
            // Both compressed and processed samples preserve PQ color tags.
            // No intermediate 8-bit texture, SDR conversion or forced headroom.
            if #available(iOS 26.0, macOS 26.0, macCatalyst 26.0, *) {
                layer?.preferredDynamicRange = hdr ? .high : .standard
            } else {
                layer?.wantsExtendedDynamicRangeContent = hdr
            }
        }
    }
    private func makeFormat(_ sets: [Data], hevc: Bool) throws -> CMVideoFormatDescription {
        let result: CMVideoFormatDescription
        do {
            result = try hevc ? CMVideoFormatDescription(hevcParameterSets: sets, nalUnitHeaderLength: 4)
                              : CMVideoFormatDescription(h264ParameterSets: sets, nalUnitHeaderLength: 4)
        } catch { throw MediaError.videoFormat }
        // Diagnostic labels are not CoreMedia extension keys. Use the SDK constants:
        // the three color keys and GammaLevel have CVImageBuffer-prefixed values.
        let colorKeys: [(String, CFString)] = [
            ("ColorPrimaries", kCMFormatDescriptionExtension_ColorPrimaries),
            ("TransferFunction", kCMFormatDescriptionExtension_TransferFunction),
            ("YCbCrMatrix", kCMFormatDescriptionExtension_YCbCrMatrix),
            ("FullRangeVideo", kCMFormatDescriptionExtension_FullRangeVideo),
            ("GammaLevel", kCMFormatDescriptionExtension_GammaLevel),
            ("BitsPerComponent", kCMFormatDescriptionExtension_BitsPerComponent)
        ]
        var colorFields: [String: String] = [:]
        for (label, key) in colorKeys {
            colorFields[label] = CMFormatDescriptionGetExtension(result, extensionKey: key)
                .map { String(describing: $0) } ?? "absent"
        }
        diagnostics.setVideoFormat(colorFields)
        return result
    }
    private func makeSample(_ data: Data, format: CMVideoFormatDescription, timestamp: UInt64, idr: Bool) throws -> CMSampleBuffer {
        var block: CMBlockBuffer?
        guard CMBlockBufferCreateWithMemoryBlock(allocator: kCFAllocatorDefault, memoryBlock: nil,
            blockLength: data.count, blockAllocator: kCFAllocatorDefault, customBlockSource: nil,
            offsetToData: 0, dataLength: data.count, flags: 0, blockBufferOut: &block) == noErr, let block else { throw MediaError.videoBuffer }
        let copied = data.withUnsafeBytes { CMBlockBufferReplaceDataBytes(with: $0.baseAddress!, blockBuffer: block, offsetIntoDestination: 0, dataLength: data.count) }
        guard copied == noErr else { throw MediaError.videoBuffer }
        var timing = CMSampleTimingInfo(duration: .invalid,
            presentationTimeStamp: CMTime(value: Int64(clamping: timestamp), timescale: 1_000_000), decodeTimeStamp: .invalid)
        var length = data.count, sample: CMSampleBuffer?
        guard CMSampleBufferCreateReady(allocator: kCFAllocatorDefault, dataBuffer: block, formatDescription: format,
            sampleCount: 1, sampleTimingEntryCount: 1, sampleTimingArray: &timing,
            sampleSizeEntryCount: 1, sampleSizeArray: &length, sampleBufferOut: &sample) == noErr, let sample else { throw MediaError.videoBuffer }
        if let array = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: true) {
            let dictionary = unsafeBitCast(CFArrayGetValueAtIndex(array, 0), to: CFMutableDictionary.self)
            if !idr { CFDictionarySetValue(dictionary, Unmanaged.passUnretained(kCMSampleAttachmentKey_NotSync).toOpaque(), Unmanaged.passUnretained(kCFBooleanTrue).toOpaque()) }
        }
        return sample
    }
}

enum MediaError: Error, LocalizedError {
    case videoFormat, videoBuffer, videoDecoder, audioFormat
    var errorDescription: String? {
        switch self {
        case .audioFormat: return "音频格式无法播放。"
        default: return "视频解码失败，已释放触控，请重新连接。"
        }
    }
}


import VideoToolbox

// One decoder for the current GOP. Decode every reference frame, but bound
// outstanding display work. A retired decoder can never enqueue after flush.
private final class LocalPQRenderer {
    private let decoder: VTDecompressionSession
    private let display: AVSampleBufferVideoRenderer
    private let diagnostics: ClientDiagnostics
    private let work = DispatchQueue(label: "stream.pq", qos: .userInteractive)
    private let slots = DispatchSemaphore(value: 3)
    private let lock = NSLock()
    private var live = true
    private var last = CMTime.invalid
    private var effect: PhoneExposure?
    private let failure: () -> Void

    init(format: CMVideoFormatDescription, display: AVSampleBufferVideoRenderer,
         diagnostics: ClientDiagnostics, failure: @escaping () -> Void) throws {
        self.display = display
        self.diagnostics = diagnostics
        self.failure = failure
        let attributes: [CFString: Any] = [
            kCVPixelBufferPixelFormatTypeKey: kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange,
            kCVPixelBufferMetalCompatibilityKey: true, kCVPixelBufferIOSurfacePropertiesKey: [:] as [String: Any]]
        let spec = [kVTVideoDecoderSpecification_RequireHardwareAcceleratedVideoDecoder: true] as CFDictionary
        var session: VTDecompressionSession?
        guard VTDecompressionSessionCreate(allocator: nil, formatDescription: format,
            decoderSpecification: spec, imageBufferAttributes: attributes as CFDictionary,
            outputCallback: nil, decompressionSessionOut: &session) == noErr, let session else { throw MediaError.videoDecoder }
        decoder = session
        VTSessionSetProperty(session, key: kVTDecompressionPropertyKey_RealTime, value: kCFBooleanTrue)
    }

    func invalidate() {
        lock.lock(); live = false; lock.unlock()
        VTDecompressionSessionInvalidate(decoder)
    }

    func decode(_ sample: CMSampleBuffer, ev: Int) {
        let time = CMSampleBufferGetOutputPresentationTimeStamp(sample)
        let duration = CMSampleBufferGetDuration(sample)
        let status = VTDecompressionSessionDecodeFrame(decoder, sampleBuffer: sample,
            flags: [._EnableAsynchronousDecompression], infoFlagsOut: nil) { [weak self] status, _, image, _, _ in
            guard let self else { return }
            guard status == noErr, let image else { self.fail(); return }
            guard self.slots.wait(timeout: .now()) == .success else {
                self.diagnostics.count("phone_exposure_busy_drops"); return
            }
            self.work.async {
                do {
                    if self.effect == nil {
                        self.effect = try PhoneExposure(width: CVPixelBufferGetWidth(image), height: CVPixelBufferGetHeight(image))
                    }
                    let start = ProcessInfo.processInfo.systemUptime
                    try self.effect?.submit(image, ev: ev) { output in
                        defer { self.slots.signal() }
                        guard let output else { self.fail(); return }
                        self.diagnostics.observe("phone_exposure_ms", (ProcessInfo.processInfo.systemUptime - start) * 1000)
                        self.present(output, time, duration)
                    }
                } catch { self.slots.signal(); self.fail() }
            }
        }
        if status != noErr { fail() }
    }

    private func fail() {
        lock.lock()
        let notify = live
        live = false
        lock.unlock()
        if notify { failure() }
    }

    private func present(_ image: CVPixelBuffer, _ time: CMTime, _ duration: CMTime) {
        var format: CMVideoFormatDescription?
        var sample: CMSampleBuffer?
        var timing = CMSampleTimingInfo(duration: duration, presentationTimeStamp: time, decodeTimeStamp: .invalid)
        guard CMVideoFormatDescriptionCreateForImageBuffer(allocator: nil, imageBuffer: image,
            formatDescriptionOut: &format) == noErr, let format,
            CMSampleBufferCreateReadyWithImageBuffer(allocator: nil, imageBuffer: image,
                formatDescription: format, sampleTiming: &timing, sampleBufferOut: &sample) == noErr,
            let sample else { fail(); return }
        lock.lock(); defer { lock.unlock() }
        guard live else { return }
        guard !last.isValid || CMTimeCompare(time, last) > 0 else {
            diagnostics.count("phone_exposure_late_drops"); return
        }
        last = time
        display.enqueue(sample)
        diagnostics.count("phone_exposure_presented")
    }
}
