import AVFoundation
import Foundation

/// The receive queue only passes through immutable packets. Never wait there for
/// file I/O, AVFoundation, Photos, or delivery of UI state.
final class StreamRecorder {
    enum State {
        case idle, waiting, recording(Date), saving, saved([URL], String?), failed(String)
    }
    var onState: ((State) -> Void)?
    private let directory: URL
    private let queue = DispatchQueue(label: "stream.movie", qos: .userInitiated)
    private let lock = NSLock()
    private var active: MovieSeries?
    private var accepting = false
    private var queuedBytes = 0
    private var queuedCount = 0

    init(directory: URL = URL.documentsDirectory.appendingPathComponent("录像", isDirectory: true)) {
        self.directory = directory
    }

    func start() {
        lock.lock(); defer { lock.unlock() }
        guard active == nil else { return }
        let movie = MovieSeries(directory: directory, queue: queue)
        active = movie
        accepting = true
        report(.waiting)
        queue.async {
            do { try movie.prepare() }
            catch { self.finish(movie, warning: error.localizedDescription) }
        }
        queue.asyncAfter(deadline: .now() + 8) { [weak self, weak movie] in
            guard let self, let movie, !movie.started else { return }
            self.finish(movie, warning: "未收到完整关键帧，请稍后重试")
        }
    }

    func receive(_ packet: StreamPacket) {
        lock.lock(); defer { lock.unlock() }
        guard accepting, let movie = active else { return }
        // At 160 Mbps this holds about a second, even during a storage stall.
        guard queuedBytes + packet.payload.count <= 24 * 1024 * 1024, queuedCount < 320 else {
            accepting = false
            queue.async { self.finish(movie, warning: "写入速度不足，录制提前结束") }
            return
        }
        queuedBytes += packet.payload.count
        queuedCount += 1
        queue.async {
            defer {
                self.lock.lock()
                self.queuedBytes -= packet.payload.count
                self.queuedCount -= 1
                self.lock.unlock()
            }
            guard !movie.finishing else { return }
            do {
                let started = movie.started
                try autoreleasepool { try movie.append(packet) }
                if !started && movie.started { self.report(.recording(Date())) }
            } catch { self.finish(movie, warning: error.localizedDescription) }
        }
    }

    func stop() {
        lock.lock(); defer { lock.unlock() }
        guard accepting, let movie = active else { return }
        accepting = false
        queue.async { self.finish(movie, warning: nil) }
    }

    private func report(_ state: State) {
        DispatchQueue.main.async { self.onState?(state) }
    }

    private func finish(_ movie: MovieSeries, warning: String?) {
        guard !movie.finishing else { return }
        movie.finishing = true
        lock.lock(); accepting = false; lock.unlock()
        report(.saving)
        movie.close(warning: warning) { state in
            self.queue.async {
                self.lock.lock()
                self.active = nil
                self.report(state)
                self.lock.unlock()
            }
        }
    }
}

private struct MovieError: LocalizedError {
    let errorDescription: String?
    init(_ text: String) { errorDescription = text }
}

/// A codec or color format change starts a new passthrough MOV at the incoming IDR. Finish
/// old writers asynchronously and publish all successful files in source order.
private final class MovieSeries {
    let directory: URL
    let queue: DispatchQueue
    private var movie: Movie
    private var outputs: [URL?] = []
    private var closing = 0
    private var issue: String?
    private let group = DispatchGroup()
    var started: Bool { !outputs.isEmpty || movie.started }
    var finishing = false

    init(directory: URL, queue: DispatchQueue) {
        self.directory = directory
        self.queue = queue
        movie = Movie(directory: directory)
    }

    func prepare() throws { try movie.prepare() }
    func append(_ packet: StreamPacket) throws {
        let access = packet.kind == .video ? try VideoAccessUnit(packet) : nil
        if let access, movie.started, movie.needsNewSegment(access) {
            guard access.idr, access.parameterSets != nil else { return }
            guard closing < 2 else { throw MovieError("录像分段写入过慢，已停止录制") }
            finalizeSegment()
            movie = Movie(directory: directory)
            try movie.prepare()
        }
        try movie.append(packet, access: access)
    }

    private func finalizeSegment() {
        let index = outputs.count
        outputs.append(nil)
        closing += 1
        group.enter()
        movie.close { result in
            self.queue.async {
                switch result {
                case .success(let url): self.outputs[index] = url
                case .failure(let error): self.issue = self.issue ?? error.localizedDescription
                }
                self.closing -= 1
                self.group.leave()
            }
        }
    }
    func close(warning: String?, completion: @escaping (StreamRecorder.State) -> Void) {
        issue = warning ?? issue
        finalizeSegment()
        group.notify(queue: queue) {
            let files = self.outputs.compactMap { $0 }
            completion(files.isEmpty ? .failed(self.issue ?? "录像未能保存") : .saved(files, self.issue))
        }
    }
}

/// One file per continuous codec and source clock. The host sends no B frames.
private final class Movie {
    private let directory: URL
    private let output: URL
    private var writer: AVAssetWriter?
    private var video: AVAssetWriterInput?
    private var audio: AVAssetWriterInput?
    private var format: CMVideoFormatDescription?
    private var soundFormat: CMAudioFormatDescription?
    private var parameterSets: [Data]?
    private var hevc = false
    private var origin: UInt64?
    private var lastVideo: UInt64?
    private var lastAudioEnd: Int64 = 0
    private var audioLead = [StreamPacket]()
    private var checkSpaceAt: TimeInterval = 0
    var started: Bool { lastVideo != nil }

    func needsNewSegment(_ access: VideoAccessUnit) -> Bool {
        if hevc != access.hevc { return true }
        // SDR and Main 10 PQ use the same wire marker but distinct hvcC records.
        guard access.idr, let sets = access.parameterSets else { return false }
        return sets != parameterSets
    }

    init(directory: URL) {
        self.directory = directory
        output = directory.appendingPathComponent("原神-" + UUID().uuidString + ".mov")
    }

    func prepare() throws {
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        try checkSpace()
    }

    private func checkSpace() throws {
        let now = ProcessInfo.processInfo.systemUptime
        guard now >= checkSpaceAt else { return }
        checkSpaceAt = now + 1
        let available = try directory.resourceValues(forKeys: [.volumeAvailableCapacityKey]).volumeAvailableCapacity
        if let available, available < 512 * 1024 * 1024 {
            throw MovieError("可用空间不足 512 MB，已停止录制")
        }
    }

    func append(_ packet: StreamPacket, access: VideoAccessUnit?) throws {
        try checkSpace()
        if packet.kind == .audio {
            if origin == nil {
                audioLead.append(packet)
                if audioLead.count > 32 { audioLead.removeFirst() }
            } else { try appendAudio(packet) }
            return
        }
        guard let access else { throw StreamProtocolError.invalidVideo }
        let idr = access.idr
        let timestamp = packet.timestampMicroseconds
        if origin == nil {
            guard idr, let sets = access.parameterSets else { return }
            parameterSets = sets
            hevc = access.hevc
            try open(sets)
            origin = timestamp
        } else if let sets = access.parameterSets, sets != parameterSets {
            throw MovieError("画面格式已改变，录制提前结束")
        }
        guard let origin, let video, let format else { throw MovieError("无法创建视频轨道") }
        if let lastVideo, timestamp <= lastVideo { throw MovieError("视频时间戳不连续，录制提前结束") }
        // MOV stores parameter sets in avcC/hvcC and length-prefixed NAL units.
        let data = AnnexB.avcc(access.samples)
        let pts = CMTime(value: Int64(clamping: timestamp - origin), timescale: 1_000_000)
        let sample = try buffer(data, format, pts, duration: CMTime(value: 1, timescale: 60), count: 1)
        if !idr, let attachments = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: true) {
            let flags = unsafeBitCast(CFArrayGetValueAtIndex(attachments, 0), to: CFMutableDictionary.self)
            CFDictionarySetValue(flags, Unmanaged.passUnretained(kCMSampleAttachmentKey_NotSync).toOpaque(),
                                 Unmanaged.passUnretained(kCFBooleanTrue).toOpaque())
        }
        try write(sample, to: video)
        lastVideo = timestamp
        if !audioLead.isEmpty {
            for packet in audioLead { try appendAudio(packet) }
            audioLead.removeAll()
        }
    }

    private func open(_ sets: [Data]) throws {
        let desc = try hevc ? CMVideoFormatDescription(hevcParameterSets: sets, nalUnitHeaderLength: 4)
                            : CMVideoFormatDescription(h264ParameterSets: sets, nalUnitHeaderLength: 4)
        var pcm = AudioStreamBasicDescription(mSampleRate: 48_000, mFormatID: kAudioFormatLinearPCM,
            mFormatFlags: kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked, mBytesPerPacket: 8,
            mFramesPerPacket: 1, mBytesPerFrame: 8, mChannelsPerFrame: 2, mBitsPerChannel: 32, mReserved: 0)
        var audioDesc: CMAudioFormatDescription?
        guard CMAudioFormatDescriptionCreate(allocator: nil, asbd: &pcm, layoutSize: 0, layout: nil,
            magicCookieSize: 0, magicCookie: nil, extensions: nil, formatDescriptionOut: &audioDesc) == noErr,
              let audioDesc else { throw MovieError("无法创建游戏音轨") }
        let w = try AVAssetWriter(outputURL: output, fileType: .mov)
        let v = AVAssetWriterInput(mediaType: .video, outputSettings: nil, sourceFormatHint: desc)
        let a = AVAssetWriterInput(mediaType: .audio, outputSettings: nil, sourceFormatHint: audioDesc)
        v.mediaTimeScale = 1_000_000
        for track in [v, a] {
            track.expectsMediaDataInRealTime = true
            guard w.canAdd(track) else { throw MovieError("设备无法封装原始串流") }
            w.add(track)
        }
        guard w.startWriting() else { throw w.error ?? MovieError("无法开始录制") }
        w.startSession(atSourceTime: .zero)
        writer = w; video = v; audio = a; format = desc; soundFormat = audioDesc
    }

    private func appendAudio(_ packet: StreamPacket) throws {
        guard let origin, let audio, let soundFormat else { return }
        // Trim a packet straddling the first IDR to the nearest PCM frame.
        let delta = Int64(clamping: packet.timestampMicroseconds) - Int64(clamping: origin)
        let start = CMTimeConvertScale(CMTime(value: delta, timescale: 1_000_000),
                                      timescale: 48_000, method: .default).value
        let frames = packet.payload.count / 8
        guard start > lastAudioEnd - Int64(frames) else { return }
        let first = max(start, lastAudioEnd)
        let skip = Int(first - start)
        let sample = try buffer(packet.payload.dropFirst(skip * 8), soundFormat,
            CMTime(value: first, timescale: 48_000), duration: CMTime(value: 1, timescale: 48_000), count: frames - skip)
        try write(sample, to: audio)
        lastAudioEnd = start + Int64(frames)
    }

    private func buffer(_ data: Data, _ format: CMFormatDescription, _ pts: CMTime,
                        duration: CMTime, count: Int) throws -> CMSampleBuffer {
        let fail = MovieError("无法封装影音数据")
        var block: CMBlockBuffer?
        guard !data.isEmpty, count > 0,
              CMBlockBufferCreateWithMemoryBlock(allocator: nil, memoryBlock: nil, blockLength: data.count,
                blockAllocator: nil, customBlockSource: nil, offsetToData: 0, dataLength: data.count,
                flags: 0, blockBufferOut: &block) == noErr, let block else { throw fail }
        guard data.withUnsafeBytes({ CMBlockBufferReplaceDataBytes(with: $0.baseAddress!, blockBuffer: block,
            offsetIntoDestination: 0, dataLength: data.count) }) == noErr else { throw fail }
        var timing = CMSampleTimingInfo(duration: duration, presentationTimeStamp: pts, decodeTimeStamp: .invalid)
        var size = data.count / count, sample: CMSampleBuffer?
        guard CMSampleBufferCreateReady(allocator: nil, dataBuffer: block, formatDescription: format,
            sampleCount: count, sampleTimingEntryCount: 1, sampleTimingArray: &timing, sampleSizeEntryCount: 1,
            sampleSizeArray: &size, sampleBufferOut: &sample) == noErr, let sample else { throw fail }
        return sample
    }

    private func write(_ sample: CMSampleBuffer, to track: AVAssetWriterInput) throws {
        guard let writer else { throw MovieError("无法开始录制") }
        let limit = ProcessInfo.processInfo.systemUptime + 0.25
        while !track.isReadyForMoreMediaData && writer.status == .writing {
            guard ProcessInfo.processInfo.systemUptime < limit else { throw MovieError("存储写入过慢，录制提前结束") }
            Thread.sleep(forTimeInterval: 0.002)
        }
        guard writer.status == .writing, track.append(sample) else { throw writer.error ?? MovieError("写入录像失败") }
    }

    func close(completion: @escaping (Result<URL, MovieError>) -> Void) {
        guard let writer, started, writer.status == .writing else {
            if writer?.status == .writing { writer?.cancelWriting() }
            try? FileManager.default.removeItem(at: output)
            completion(.failure(MovieError(writer?.error?.localizedDescription ?? "已取消录制，尚未收到关键帧")))
            return
        }
        video?.markAsFinished()
        audio?.markAsFinished()
        writer.finishWriting { [output] in
            if writer.status == .completed {
                completion(.success(output))
            } else {
                try? FileManager.default.removeItem(at: output)
                completion(.failure(MovieError(writer.error?.localizedDescription ?? "录像未能保存")))
            }
        }
    }
}
