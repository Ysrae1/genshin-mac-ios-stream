import Foundation

@main
struct StreamRecorderTests {
    static func waitForResult(_ done: () -> Bool) {
        let deadline = Date().addingTimeInterval(10)
        while !done(), Date() < deadline {
            RunLoop.main.run(until: Date().addingTimeInterval(0.01))
        }
        precondition(done(), "No terminal recorder callback")
    }

    static func main() throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let directory = root.appendingPathComponent("output", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let video = try Data(contentsOf: root.appendingPathComponent("source.h264"))
        let audio = try Data(contentsOf: root.appendingPathComponent("source.f32"))
        var frames = [Data]()
        // The fixture includes an AUD before every access unit. The stream uses
        // four-byte start codes, including for multi-slice frames.
        for unit in try AnnexB.units(video) {
            if unit.first! & 31 == 9 { frames.append(Data()) }
            frames[frames.count - 1].append(contentsOf: [0, 0, 0, 1])
            frames[frames.count - 1].append(unit)
        }
        precondition(frames.count == 60 && audio.count == 48000 * 8)
        let dimensions = (ProcessInfo.processInfo.environment["STREAM_TEST_SIZE"] ?? "320x180")
            .split(separator: "x").compactMap { UInt32($0) }
        let origin: UInt64 = 9_876_543_210
        func packet(_ frame: Int, _ time: UInt64) -> StreamPacket {
            StreamPacket(kind: .video, timestampMicroseconds: time, a: dimensions[0], b: dimensions[1], payload: frames[frame])
        }

        // A first P frame cannot seed a playable file. Stopping must leave no movie.
        let recorder = StreamRecorder(directory: directory)
        var failed = false
        recorder.onState = { state in
            precondition(Thread.isMainThread)
            switch state {
            case .saved, .recording: fatalError("Started without a key frame")
            case .failed: failed = true
            default: break
            }
        }
        recorder.start()
        recorder.receive(packet(1, origin - 15_000))
        recorder.stop()
        waitForResult { failed }
        let leftovers = try FileManager.default.contentsOfDirectory(atPath: directory.path)
        precondition(leftovers.isEmpty, "Unexpected files after stopping before IDR")

        // Reuse after a failed start, begin midway through a GOP, then pass
        // two complete GOPs with an uneven cadence and continuous game audio.
        var result: URL?
        var didRecord = false
        recorder.onState = { state in
            precondition(Thread.isMainThread)
            switch state {
            case .recording: didRecord = true
            case let .saved(urls, warning):
                precondition(warning == nil, warning ?? "")
                precondition(urls.count == 1)
                result = urls[0]
            case let .failed(message): fatalError(message)
            default: break
            }
        }
        recorder.start()
        recorder.receive(packet(1, origin - 15_000))
        for chunk in 0..<100 {
            let time = origin + UInt64(chunk * 10_000)
            if let i = [0, 2, 3].firstIndex(of: chunk % 5) {
                recorder.receive(packet(chunk / 5 * 3 + i, time))
            }
            let offset = chunk * 480 * 8
            recorder.receive(StreamPacket(kind: .audio, timestampMicroseconds: time, a: 48_000, b: 2,
                                          payload: audio.subdata(in: offset..<(offset + 480 * 8))))
            RunLoop.main.run(until: Date().addingTimeInterval(0.01))
        }
        recorder.stop()
        recorder.stop() // User stop and stream retirement may coincide.
        waitForResult { result != nil }
        let saved = result!
        precondition(didRecord && saved.pathExtension.lowercased() == "mov")
        precondition(saved.deletingLastPathComponent().standardizedFileURL.path == directory.standardizedFileURL.path)
        try FileManager.default.moveItem(at: saved, to: root.appendingPathComponent("recorded.mov"))

        let hevc = try Data(contentsOf: root.appendingPathComponent("source.hevc"))
        var hevcFrames = [Data]()
        for unit in try AnnexB.units(hevc) {
            if (unit.first! >> 1) & 63 == 35 { hevcFrames.append(Data()) }
            hevcFrames[hevcFrames.count - 1].append(contentsOf: [0, 0, 0, 1])
            hevcFrames[hevcFrames.count - 1].append(unit)
        }
        precondition(hevcFrames.count == 60)
        var segments = [URL]()
        recorder.onState = { state in
            switch state {
            case .saved(let files, let warning):
                precondition(warning == nil && files.count == 3)
                segments = files
            case .failed(let error): fatalError(error)
            default: break
            }
        }
        recorder.start()
        for index in 0..<3 {
            let isHEVC = index == 1
            for frame in 0..<60 {
                let time = origin + UInt64(index * 1_000_000 + frame * 1_000_000 / 60)
                recorder.receive(StreamPacket(kind: .video, timestampMicroseconds: time, a: dimensions[0],
                    b: dimensions[1], payload: isHEVC ? hevcFrames[frame] : frames[frame], isHEVC: isHEVC))
                let start = frame * 800 * 8
                recorder.receive(StreamPacket(kind: .audio, timestampMicroseconds: time, a: 48_000, b: 2,
                                               payload: audio.subdata(in: start..<(start + 800 * 8))))
                RunLoop.main.run(until: Date().addingTimeInterval(0.005))
            }
        }
        recorder.stop()
        waitForResult { !segments.isEmpty }
        for (index, file) in segments.enumerated() {
            try FileManager.default.moveItem(at: file, to: root.appendingPathComponent("part-\(index).mov"))
        }

        // A file where the destination directory should be must fail cleanly.
        let blocked = StreamRecorder(directory: root.appendingPathComponent("source.f32"))
        var rejected = false
        blocked.onState = { state in
            switch state {
            case .failed: rejected = true
            case .saved: fatalError("Unexpected success with invalid destination")
            default: break
            }
        }
        blocked.start()
        blocked.receive(packet(0, origin))
        waitForResult { rejected }
        print("Recorder start, stop, restart and failure handling passed.")
    }
}
