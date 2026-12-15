import AVFoundation
import Foundation

// Keep the macOS playback test offscreen and silent. The production video,
// diagnostics, parser and recorder are compiled in directly.
struct AudioArrivalObservation {
    let uptimeSeconds: Double, sourceTimestampMicroseconds: UInt64
    let sourceGapMicroseconds: Double?, intervalSeconds: Double?
    let videoPacketsSincePreviousAudio: Int, latestVideoSourceMicroseconds: UInt64
    let packetFrames: Int
    var fields: [String: Double] { [:] }
}
final class StreamAudio {
    init(diagnostics: ClientDiagnostics) {}
    func prepare() throws {}
    func stop() {}
    func invalidateReference() {}
    func estimatedOutputPTS(at: Double) -> Double? { nil }
    func enqueue(_ packet: StreamPacket, observation: AudioArrivalObservation) throws { fatalError() }
}

@main struct HDRMediaTests {
    static func frames(_ source: String) throws -> [Data] {
        let data = try Data(contentsOf: URL(fileURLWithPath: source))
        var frames = [Data]()
        for nal in try AnnexB.units(data) {
            if (nal.first! >> 1) & 63 == 35 { frames.append(Data()) }
            frames[frames.count - 1].append(contentsOf: [0, 0, 0, 1])
            frames[frames.count - 1].append(nal)
        }
        return frames
    }
    static func packet(_ payload: Data, frame: Int) -> StreamPacket {
        StreamPacket(kind: .video, timestampMicroseconds: UInt64(frame * 1_000_000 / 60),
                     a: 640, b: 360, payload: payload, isHEVC: true)
    }
    static func checkTags(_ data: Data, hdr: Bool) throws {
        let access = try VideoAccessUnit(packet(data, frame: 0))
        let format = try CMVideoFormatDescription(hevcParameterSets: access.parameterSets!, nalUnitHeaderLength: 4)
        let bits = CMFormatDescriptionGetExtension(format, extensionKey: kCMFormatDescriptionExtension_BitsPerComponent)
        print("HEVC bits", bits ?? "absent" as CFString, "HDR", NativeMedia.isMain10PQ(format))
        precondition(NativeMedia.isMain10PQ(format) == hdr, "Main 10 PQ detection")
    }
    static func main() throws {
        for name in ["sdr10", "pq8", "hlg10"] {
            try checkTags(frames(name + ".hevc")[0], hdr: false)
        }
        let dir = URL(fileURLWithPath: FileManager.default.currentDirectoryPath, isDirectory: true)
        let recorder = StreamRecorder(directory: dir)
        var files = [URL]()
        recorder.onState = { event in
            switch event {
            case .saved(let urls, let warning):
                precondition(warning == nil, warning ?? "")
                files = urls
            case .failed(let msg): fatalError(msg)
            default: break
            }
        }
        let layer = AVSampleBufferDisplayLayer()
        let diagnostics = ClientDiagnostics(startsTimer: false)
        let media = NativeMedia(layer: layer, diagnostics: diagnostics)
        defer { media.stop() }
        recorder.start()
        for (i, name) in ["sdr", "hdr", "sdr"].enumerated() {
            let video = try frames(name + ".hevc")
            precondition(video.count == 30)
            try checkTags(video[0], hdr: i == 1)
            for (j, bytes) in video.enumerated() {
                let input = packet(bytes, frame: i * 30 + j)
                try media.consume(input)
                recorder.receive(input)
                recorder.receive(StreamPacket(kind: .audio, timestampMicroseconds: input.timestampMicroseconds,
                    a: 48_000, b: 2, payload: Data(repeating: 0, count: 800 * 8)))
                RunLoop.main.run(until: Date().addingTimeInterval(1 / 60.0))
            }
            precondition(diagnostics.videoTotals().hdrPQ == (i == 1))
            precondition(media.renderer.status == .rendering, "renderer did not accept HEVC")
            // Before the first HDR switch, preserve AVSampleBufferDisplayLayer's
            // platform default (macOS 27 starts at .high even for SDR).
            if #available(macOS 26, *), i > 0 {
                precondition(layer.preferredDynamicRange == (i == 1 ? .high : .standard))
            }
        }
        recorder.stop()
        let deadline = Date().addingTimeInterval(5)
        while files.isEmpty && Date() < deadline {
            RunLoop.main.run(until: Date().addingTimeInterval(0.01))
        }
        precondition(files.count == 3, "SDR → PQ → SDR must produce three files")
        for (i, url) in files.enumerated() {
            try FileManager.default.moveItem(at: url, to: dir.appendingPathComponent("segment-\(i).mov"))
        }
    }
}
