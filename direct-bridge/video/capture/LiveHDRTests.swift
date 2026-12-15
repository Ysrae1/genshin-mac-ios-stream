// No screen or audio capture. Replace only the SCK updateConfiguration callback.
import Foundation
import ScreenCaptureKit
import VideoToolbox
import Darwin

@main enum LiveHDRTests {
    static func frame(_ index: Int64, _ codec: VideoCodec, tagged: Bool = true) throws -> CMSampleBuffer {
        var result: CVPixelBuffer?
        let format = codec.hdr ? kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange : kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        try checked(CVPixelBufferCreate(nil, 2622, 1206, format,
            [kCVPixelBufferIOSurfacePropertiesKey: [:]] as CFDictionary, &result), "pixels")
        let image = result!
        CVPixelBufferLockBaseAddress(image, [])
        for p in 0..<2 {
            let base = CVPixelBufferGetBaseAddressOfPlane(image, p)!
            let stride = CVPixelBufferGetBytesPerRowOfPlane(image, p)
            let height = CVPixelBufferGetHeightOfPlane(image, p)
            if codec.hdr {
                // ST 2084 limited range neutral gray steps at ~0, 100, 203, 600, 1000, 1600 nits.
                let codes: [UInt16] = [64,509,573,674,723,767]
                let line = (0..<(stride/2)).map { x in (p == 0 ? codes[min(5,x/437)] : 512) << 6 }
                line.withUnsafeBytes { row in
                    for y in 0..<height { memcpy(base.advanced(by:y*stride), row.baseAddress!, stride) }
                }
            } else { memset(base, p == 0 ? 48 : 128, stride*height) }
        }
        CVPixelBufferUnlockBaseAddress(image, [])
        if tagged {
            CVBufferSetAttachment(image, kCVImageBufferColorPrimariesKey, codec.primaries, .shouldPropagate)
            CVBufferSetAttachment(image, kCVImageBufferTransferFunctionKey, codec.transfer, .shouldPropagate)
            CVBufferSetAttachment(image, kCVImageBufferYCbCrMatrixKey, codec.matrix, .shouldPropagate)
        }
        let timing = CMSampleTimingInfo(duration: CMTime(value:1,timescale:60),
            presentationTimeStamp:CMTime(value:index,timescale:60), decodeTimeStamp:.invalid)
        return try CMSampleBuffer(imageBuffer:image, formatDescription: CMVideoFormatDescription(imageBuffer:image), sampleTiming:timing)
    }

    static func verifyExposure(_ image: CVPixelBuffer) throws {
        let effect = try HDRExposure(width:2622,height:1206)
        func read(_ buffer: CVPixelBuffer) -> [Int] {
            CVPixelBufferLockBaseAddress(buffer,.readOnly)
            defer { CVPixelBufferUnlockBaseAddress(buffer,.readOnly) }
            let y = CVPixelBufferGetBaseAddressOfPlane(buffer,0)!.assumingMemoryBound(to:UInt16.self)
            let uv = CVPixelBufferGetBaseAddressOfPlane(buffer,1)!.assumingMemoryBound(to:UInt16.self)
            precondition(uv[0] == 512 << 6 && uv[1] == 512 << 6)
            return (0..<6).map { Int(y[$0*437+218] >> 6) }
        }
        let source = read(image)
        let original = try effect.apply(image)
        precondition(original === image)
        func pq(_ value: Int) -> Double {
            let p = pow((Double(value)-64)/876,32.0/2523)
            return pow(max(0,p-3424.0/4096)/(2413.0/128-2392.0/128*p),16384.0/2610)
        }
        for value in [-200, -133, -100, -50, 100, 0] {
            effect.set(value)
            let result = try effect.apply(image)
            precondition(VideoCodec.hevcHDR.accepts(result))
            let measured = read(result)
            precondition(measured[0] == 64)
            for k in 1...5 {
                let relative = pq(measured[k])/pq(source[k])
                precondition(abs(relative / exp2(Double(value)/100)-1) < 0.01)
            }
            if value == 0 { precondition(result === image && measured == source) }
            print(value,measured)
        }
        effect.set(-100)
        var ms = [Double]()
        for _ in 0..<60 {
            let start = DispatchTime.now().uptimeNanoseconds
            try autoreleasepool { _ = try effect.apply(image) }
            ms.append(Double(DispatchTime.now().uptimeNanoseconds-start)/1e6)
        }
        ms.sort()
        print("2622x1206 x420 warmed Metal pass wall ms p50/p95/max",ms[29],ms[56],ms[59])
    }
    static func main() throws {
        guard #available(macOS 26.0, *), VideoCodec.supportsHDR else { return }
        var pair = [Int32](repeating: -1, count: 2)
        precondition(socketpair(AF_UNIX, SOCK_DGRAM, 0, &pair) == 0)
        defer { close(pair[0]) }
        var timeout = timeval(tv_sec: 2, tv_usec: 0)
        precondition(setsockopt(pair[0], SOL_SOCKET, SO_RCVTIMEO, &timeout,
                                socklen_t(MemoryLayout<timeval>.size)) == 0)
        func sendCommand(_ command: String) {
            precondition(command.withCString { send(pair[0], $0, command.utf8.count, 0) } == command.utf8.count)
        }
        func reply(_ expected: String) {
            var bytes = [UInt8](repeating: 0, count: 64)
            let n = recv(pair[0], &bytes, bytes.count, 0)
            let response = String(decoding: bytes.prefix(max(0,n)), as: UTF8.self)
            precondition(response == expected, "got \(response), expected \(expected)")
        }
        let capture = Capture()
        let output = DispatchSemaphore(value: 0), config = DispatchSemaphore(value: 0)
        var packets = [Data]()
        capture.testUpdate = { c, done in
            if c.captureDynamicRange == .hdrCanonicalDisplay {
                precondition(c.pixelFormat == kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange)
                precondition(c.colorSpaceName == CGColorSpace.itur_2100_PQ && c.colorMatrix == VideoCodec.hevcHDR.matrix)
            } else {
                precondition(c.captureDynamicRange == .SDR && c.pixelFormat == kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange)
            }
            done(true)
            config.signal()
        }
        try capture.testOpen(fd: pair[1]) { packet in packets.append(packet); output.signal() }
        defer { capture.testClose() }
        func wait(_ semaphore: DispatchSemaphore) { precondition(semaphore.wait(timeout:.now()+2) == .success) }
        reply("0 160000000"); reply("0 h264"); reply("0 hevc_hdr_supported")
        reply("0 exposure_supported")
        sendCommand("7 ev=-100"); reply("7 error")
        let sdr = try frame(0,.h264)
        let hdr = try frame(1,.hevcHDR)
        let bad = try frame(1,.hevcHDR,tagged:false)
        capture.testSubmit(sdr); wait(output)
        sendCommand("1 hevc_hdr"); wait(config)
        capture.testSubmit(sdr); capture.testSubmit(bad)
        sendCommand("2 40000000"); reply("2 0")
        sendCommand("12 ev=-100"); reply("12 error")
        capture.testSubmit(hdr); reply("1 hevc_hdr"); wait(output)
        precondition(packets.count == 2 && packets[1].starts(with: "GSH1".utf8))
        sendCommand("3 80000000"); reply("3 80000000")
        sendCommand("8 ev=-201"); reply("8 error")
        sendCommand("9 ev=101"); reply("9 error")
        let start = DispatchTime.now().uptimeNanoseconds
        sendCommand("10 ev=-100"); reply("10 ev=-100")
        print("first EV set ms",Double(DispatchTime.now().uptimeNanoseconds-start)/1e6)
        for n in 2...6 { capture.testSubmit(try frame(Int64(n),.hevcHDR)); wait(output) }
        if let path = CommandLine.arguments.dropFirst().first {
            let dir = URL(fileURLWithPath:path)
            try packets[1].write(to:dir.appendingPathComponent("hdr.gsh"))
            try Data(packets[1].dropFirst(24)).write(to:dir.appendingPathComponent("hdr.hevc"))
            try packets.dropFirst().reduce(Data(),+).write(to:dir.appendingPathComponent("six.gsh"))
        }
        sendCommand("4 hevc"); wait(config)
        capture.testSubmit(hdr); capture.testSubmit(try frame(7,.hevc))
        reply("4 hevc"); wait(output)
        sendCommand("11 ev=0"); reply("11 error")
        sendCommand("5 hevc_hdr"); wait(config)
        capture.testSubmit(bad); reply("5 error"); wait(config)
        capture.testSubmit(hdr); capture.testSubmit(try frame(8,.hevc)); wait(output)
        sendCommand("6 h264"); reply("6 h264"); capture.testSubmit(try frame(9,.h264)); wait(output)
        precondition(packets.count == 10)
        for (n, packet) in packets.enumerated() {
            precondition(packet.starts(with:(n == 0 || n == 9 ? "GSV1" : "GSH1").utf8))
            let pts = packet[8..<16].reduce(UInt64(0)) { ($0 << 8) | UInt64($1) }
            precondition(pts == UInt64((Double(n)*1_000_000/60).rounded()))
        }
        print("SDR -> HDR Main10 -> HEVC SDR -> rejected untagged HDR -> H264, 10 ordered frames")
        try verifyExposure(hdr.imageBuffer!)
    }
}
