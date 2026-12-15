import CoreVideo
import Foundation

// Offline on a Metal-capable Mac. No display, decoder, or stream is involved.
@main
enum PhoneExposureTests {
    static func main() throws {
        let width = 2622, height = 1206
        let filter = try PhoneExposure(width: width, height: height)
        var image: CVPixelBuffer?
        let attrs: [CFString: Any] = [kCVPixelBufferMetalCompatibilityKey: true,
                                    kCVPixelBufferIOSurfacePropertiesKey: [:] as [String: Any]]
        precondition(CVPixelBufferCreate(nil, width, height, kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange,
                                         attrs as CFDictionary, &image) == kCVReturnSuccess)
        let input = image!
        let codes: [UInt16] = [64, 326, 509, 723]
        CVPixelBufferLockBaseAddress(input, [])
        for plane in 0...1 {
            let base = CVPixelBufferGetBaseAddressOfPlane(input, plane)!
            let rowBytes = CVPixelBufferGetBytesPerRowOfPlane(input, plane)
            for y in 0..<CVPixelBufferGetHeightOfPlane(input, plane) {
                let row = base.advanced(by: rowBytes * y).assumingMemoryBound(to: UInt16.self)
                for x in 0..<width { row[x] = (plane == 0 ? codes[x / 2 % codes.count] : 512) << 6 }
            }
        }
        CVPixelBufferUnlockBaseAddress(input, [])
        var bypass = false
        try filter.submit(input, ev: 0) { bypass = $0 === input }
        precondition(bypass)
        do {
            try filter.submit(input, ev: 101) { _ in fatalError("invalid EV callback") }
            fatalError("invalid EV accepted")
        } catch {}

        let done = DispatchGroup()
        for ev in [-100, 100, -133, -200, -200, -17] {
            done.enter()
            try filter.submit(input, ev: ev) { result in
                defer { done.leave() }
                precondition(!Thread.isMainThread)
                guard let frame = result else { fatalError("Metal command failed") }
                precondition(frame !== input)
                precondition(CVBufferCopyAttachment(frame, kCVImageBufferTransferFunctionKey, nil) as? String ==
                             kCVImageBufferTransferFunction_SMPTE_ST_2084_PQ as String)
                CVPixelBufferLockBaseAddress(frame, .readOnly)
                defer { CVPixelBufferUnlockBaseAddress(frame, .readOnly) }
                let y = CVPixelBufferGetBaseAddressOfPlane(frame, 0)!.assumingMemoryBound(to: UInt16.self)
                let uv = CVPixelBufferGetBaseAddressOfPlane(frame, 1)!.assumingMemoryBound(to: UInt16.self)
                precondition(y[0] == 64 << 6)
                for i in 1..<codes.count {
                    let gain = luminance(y[2*i] >> 6) / luminance(codes[i])
                    precondition(abs(gain / exp2(Double(ev) / 100) - 1) < 0.01)
                    precondition(uv[2*i] == 512 << 6 && uv[2*i + 1] == 512 << 6)
                }
            }
        }
        precondition(done.wait(timeout: .now() + 10) == .success)
        print("Passed x420 Metal PQ gray ramp, asynchronous EV changes, zero bypass and range rejection")
    }

    private static func luminance(_ code: UInt16) -> Double {
        let v = pow((Double(code) - 64) / 876, 32.0 / 2523)
        return 10000 * pow(max(0, v - 3424.0 / 4096) / (2413.0 / 128 - 2392.0 / 128 * v), 16384.0 / 2610)
    }
}
