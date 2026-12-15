// swiftc -D CAPTURE_OFFLINE_TEST -parse-as-library GameStreamCapture.swift LiveBitrateTests.swift -o /tmp/gs-rate-test
// Synthetic NV12 only. No window or screen requested.
import Foundation
import VideoToolbox
import Darwin

@main
enum LiveBitrateTests {
    static func main() throws {
        var pair = [Int32](repeating: -1, count: 2)
        precondition(socketpair(AF_UNIX, SOCK_DGRAM, 0, &pair) == 0)
        defer { close(pair[0]) }
        var timeout = timeval(tv_sec: 2, tv_usec: 0)
        precondition(setsockopt(pair[0], SOL_SOCKET, SO_RCVTIMEO, &timeout,
                                socklen_t(MemoryLayout<timeval>.size)) == 0)
        let queue = DispatchQueue(label: "bitrate.test")
        let spec = [kVTVideoEncoderSpecification_RequireHardwareAcceleratedVideoEncoder: true,
                    kVTVideoEncoderSpecification_EnableLowLatencyRateControl: true] as CFDictionary
        var result: VTCompressionSession?
        try checked(VTCompressionSessionCreate(allocator: nil, width: 2622, height: 1206,
            codecType: kCMVideoCodecType_H264, encoderSpecification: spec,
            imageBufferAttributes: nil, compressedDataAllocator: nil, outputCallback: nil,
            refcon: nil, compressionSessionOut: &result), "create")
        let encoder = result!
        defer { VTCompressionSessionInvalidate(encoder) }
        try checked(VTSessionSetProperties(encoder, propertyDictionary: [
            kVTCompressionPropertyKey_RealTime: true,
            kVTCompressionPropertyKey_AllowFrameReordering: false,
            kVTCompressionPropertyKey_ProfileLevel: kVTProfileLevel_H264_High_AutoLevel,
            kVTCompressionPropertyKey_ExpectedFrameRate: 60,
            kVTCompressionPropertyKey_AverageBitRate: 160_000_000
        ] as CFDictionary), "configure")
        try checked(VTCompressionSessionPrepareToEncodeFrames(encoder), "prepare")
        guard let source = LiveBitrate.install(fd: pair[1], queue: queue, initial: 160_000_000,
                                              session: { encoder }) else { throw CaptureError("socketpair") }
        defer { source.cancel(); queue.sync {} }
        func expect(_ message: String?, _ answer: String) throws {
            if let message {
                let n = message.withCString { send(pair[0], $0, message.utf8.count, 0) }
                precondition(n == message.utf8.count)
            }
            var bytes = [UInt8](repeating: 0, count: 64)
            let count = recv(pair[0], &bytes, bytes.count, 0)
            let actual = String(decoding: bytes.prefix(max(0, count)), as: UTF8.self)
            guard actual == answer else { throw CaptureError("expected \(answer), got \(actual)") }
        }
        try expect(nil, "0 160000000")
        try expect("1 33300000", "1 0")
        var pixels: CVPixelBuffer?
        try checked(CVPixelBufferCreate(nil, 2622, 1206, kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
            [kCVPixelBufferIOSurfacePropertiesKey: [:]] as CFDictionary, &pixels), "pixels")
        let image = pixels!
        var totalFrames = 0
        for (index, rate) in [160, 10, 160].enumerated() {
            if index > 0 { try expect("\(index+1) \(rate*1_000_000)", "\(index+1) \(rate*1_000_000)") }
            var readback: Unmanaged<CFTypeRef>?
            let status = VTSessionCopyProperty(encoder, key: kVTCompressionPropertyKey_AverageBitRate,
                                               allocator: nil, valueOut: &readback)
            let value = (readback?.takeRetainedValue() as? NSNumber)?.intValue
            precondition(status == kVTPropertyNotSupportedErr || value == rate*1_000_000)
            var bytes = 0, dropped = 0
            // Match the host cadence. Unpaced submission tests encoder overload, not a live switch.
            let start = ProcessInfo.processInfo.systemUptime
            var lastOutput = -1
            for frame in 0..<120 {
                let delay = start + Double(frame) / 60 - ProcessInfo.processInfo.systemUptime
                if delay > 0 { Thread.sleep(forTimeInterval: delay) }
                CVPixelBufferLockBaseAddress(image, [])
                for plane in 0..<2 {
                    let base = CVPixelBufferGetBaseAddressOfPlane(image, plane)!
                    let bpr = CVPixelBufferGetBytesPerRowOfPlane(image, plane)
                    let height = CVPixelBufferGetHeightOfPlane(image, plane)
                    for row in 0..<height {
                        memset(base.advanced(by: row*bpr), Int32((row*19 + frame*23) % 230), bpr)
                    }
                }
                CVPixelBufferUnlockBaseAddress(image, [])
                let done = DispatchSemaphore(value: 0)
                let before = bytes
                var callbackStatus: OSStatus = noErr
                let code = queue.sync {
                    VTCompressionSessionEncodeFrame(encoder, imageBuffer: image,
                        presentationTimeStamp: CMTime(value: Int64(totalFrames), timescale: 60),
                        duration: CMTime(value: 1, timescale: 60), frameProperties: nil, infoFlagsOut: nil) {
                            code, flags, sample in
                            callbackStatus = code
                            if flags.contains(.frameDropped) { dropped += 1 }
                            else if let sample { bytes += CMSampleBufferGetTotalSampleSize(sample) }
                            else if code == noErr { callbackStatus = -1 }
                            done.signal()
                        }
                }
                try checked(code, "submit")
                precondition(done.wait(timeout: .now() + 2) == .success)
                try checked(callbackStatus, "encode at \(rate) Mbps frame \(frame)")
                if bytes > before { lastOutput = frame }
                totalFrames += 1
            }
            print("target Mbps", rate, "readback bps", value ?? -1, "encoded bytes", bytes, "dropped", dropped)
            guard bytes > 0 && lastOutput >= 100 else { throw CaptureError("no output at \(rate) Mbps") }
        }
        for (i, target) in LiveBitrate.targets.sorted().enumerated() {
            try expect("\(i+4) \(target)", "\(i+4) \(target)")
        }
        print("Verified all targets, unsupported target rejection and", totalFrames, "synthetic frames")
    }
}
