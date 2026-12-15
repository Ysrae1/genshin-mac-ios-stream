// swiftc -D CAPTURE_OFFLINE_TEST -parse-as-library GameStreamCapture.swift LiveCodecTests.swift -o <scratch>/codec
import Foundation
import VideoToolbox
import Darwin

@main enum LiveCodecTests {
    static func main() throws {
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
        let output = DispatchSemaphore(value: 0), unblock = DispatchSemaphore(value: 0)
        var packets = [Data]()
        try capture.testOpen(fd: pair[1]) { packet in
            packets.append(packet)
            output.signal()
            precondition(unblock.wait(timeout: .now() + 2) == .success)
        }
        defer { capture.testClose() }
        reply("0 160000000")
        reply("0 h264")
        if VideoCodec.supportsHDR { reply("0 hevc_hdr_supported"); reply("0 exposure_supported") }
        sendCommand("1 80000000"); reply("1 80000000")
        var image: CVPixelBuffer?
        try checked(CVPixelBufferCreate(nil,2622,1206,kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
            [kCVPixelBufferIOSurfacePropertiesKey: [:]] as CFDictionary,&image),"pixels")
        CVPixelBufferLockBaseAddress(image!,[])
        for p in 0..<2 {
            memset(CVPixelBufferGetBaseAddressOfPlane(image!,p),p == 0 ? 48 : 128,
                   CVPixelBufferGetBytesPerRowOfPlane(image!,p)*CVPixelBufferGetHeightOfPlane(image!,p))
        }
        CVPixelBufferUnlockBaseAddress(image!,[])
        let format = try CMVideoFormatDescription(imageBuffer:image!)
        for (index, codec) in [VideoCodec.h264,.hevc,.h264].enumerated() {
            let timing = CMSampleTimingInfo(duration: CMTime(value:1,timescale:60),
                presentationTimeStamp:CMTime(value:Int64(index),timescale:60),decodeTimeStamp:.invalid)
            capture.testSubmit(try CMSampleBuffer(imageBuffer:image!,formatDescription:format,
                sampleTiming:timing))
            precondition(output.wait(timeout:.now()+2) == .success)
            let bytes = [UInt8](packets[index])
            precondition(String(decoding: bytes.prefix(4),as:UTF8.self) == codec.magic)
            let pts = bytes[8..<16].reduce(UInt64(0)) { ($0 << 8) | UInt64($1) }
            precondition(pts == [0,16667,33333][index])
            var types = [Int]()
            for i in 24..<(bytes.count-4) where bytes[i...i+3].elementsEqual([0,0,0,1]) {
                types.append(Int(codec == .hevc ? (bytes[i+4] >> 1) & 63 : bytes[i+4] & 31))
            }
            print(codec.rawValue, pts, types)
            precondition(codec == .hevc ? Set([32,33,34]).isSubset(of:types) && types.contains { $0 == 19 || $0 == 20 } :
                Set([7,8,5]).isSubset(of:types))
            if index == 0 {
                sendCommand("2 hevc"); reply("2 error") // Output still blocked, must not commit.
                sendCommand("3 hevc")
                unblock.signal(); reply("3 hevc")
                sendCommand("4 120000000"); reply("4 120000000")
            } else if index == 1 {
                sendCommand("5 h264"); unblock.signal(); reply("5 h264")
            } else { unblock.signal() }
        }
        print("Codec changes, timeout, bitrate updates, PTS continuity and parameter sets verified.")
    }
}
