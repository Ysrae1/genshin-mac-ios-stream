import CoreVideo
import Foundation
import Metal

/// Submit decoded BT.2020 PQ x420 frames from a single serial queue.
/// The caller bounds outstanding work. Zero EV is an inline passthrough.
/// For nonzero EV, completion runs on a Metal callback thread. A synchronous
/// throw means no callback, a nil result means the GPU command failed.
final class PhoneExposure {
    private enum Failure: Error { case unsupported, invalidFrame, allocation, command }
    private let queue: MTLCommandQueue
    private let pipeline: MTLComputePipelineState
    private let cache: CVMetalTextureCache
    private let pool: CVPixelBufferPool
    private var lastLookup: (ev: Int, buffer: MTLBuffer)?

    // Match the host's HDRExposure transfer and chroma reduction exactly.
    private static let shader = """
    #include <metal_stdlib>
    using namespace metal;
    float mapPQ(float code, device const float *lut) {
        float f = saturate(code) * 4096.0f;
        uint j = min(uint(f), 4095u);
        return mix(lut[j], lut[j+1], f - float(j));
    }
    kernel void expose(texture2d<float,access::read> srcY [[texture(0)]],
                       texture2d<float,access::read> srcUV [[texture(1)]],
                       texture2d<float,access::write> dstY [[texture(2)]],
                       texture2d<float,access::write> dstUV [[texture(3)]],
                       device const float *lut [[buffer(0)]],
                       uint2 group [[thread_position_in_grid]]) {
        constexpr float pack = 64.0f/65535.0f;
        float2 cbcr = (srcUV.read(group).rg / pack - 512.0f) / 896.0f;
        float3 delta = float3(1.4746f * cbcr.y,
            -0.16455313f * cbcr.x - 0.57135313f * cbcr.y, 1.8814f * cbcr.x);
        float2 sum = 0;
        for (uint k=0; k<4; ++k) {
            uint2 p = group * 2 + uint2(k & 1, k >> 1);
            float3 rgb = (srcY.read(p).r / pack - 64.0f) / 876.0f + delta;
            rgb = float3(mapPQ(rgb.r,lut),mapPQ(rgb.g,lut),mapPQ(rgb.b,lut));
            float y = dot(rgb,float3(0.2627f,0.6780f,0.0593f));
            dstY.write(float4(round(y*876.0f+64.0f)*pack),p);
            sum += (rgb.br-y)/float2(1.8814f,1.4746f);
        }
        dstUV.write(float4(round(sum*224.0f+512.0f)*pack,0,1),group);
    }
    """

    init(width: Int, height: Int) throws {
        guard width > 0, height > 0, width.isMultiple(of: 2), height.isMultiple(of: 2),
              let device = MTLCreateSystemDefaultDevice(), let commands = device.makeCommandQueue(),
              let kernel = try device.makeLibrary(source: Self.shader, options: nil).makeFunction(name: "expose")
        else { throw Failure.unsupported }
        queue = commands
        pipeline = try device.makeComputePipelineState(function: kernel)
        var textures: CVMetalTextureCache?
        guard CVMetalTextureCacheCreate(nil, nil, device, nil, &textures) == kCVReturnSuccess,
              let textures else { throw Failure.allocation }
        cache = textures
        let attrs: [CFString: Any] = [
            kCVPixelBufferPixelFormatTypeKey: kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange,
            kCVPixelBufferWidthKey: width, kCVPixelBufferHeightKey: height,
            kCVPixelBufferMetalCompatibilityKey: true,
            kCVPixelBufferIOSurfacePropertiesKey: [:] as [String: Any]
        ]
        var buffers: CVPixelBufferPool?
        guard CVPixelBufferPoolCreate(nil, nil, attrs as CFDictionary, &buffers) == kCVReturnSuccess,
              let buffers else { throw Failure.allocation }
        pool = buffers
    }

    private func lookup(_ ev: Int) throws -> MTLBuffer {
        if let lastLookup, lastLookup.ev == ev { return lastLookup.buffer }
        // Never rewrite tables held by in-flight frames when the slider moves.
        guard let buffer = queue.device.makeBuffer(length: 4097 * MemoryLayout<Float>.stride, options: .storageModeShared)
        else { throw Failure.allocation }
        let m1 = 2610.0/16384, m2 = 2523.0/32, c1 = 3424.0/4096, c2 = 2413.0/128, c3 = 2392.0/128
        let gain = exp2(Double(ev)/100)
        let table = buffer.contents().assumingMemoryBound(to: Float.self)
        for j in 0...4096 {
            let p = pow(Double(j)/4096, 1/m2)
            let linear = pow(max(0,p-c1)/(c2-c3*p), 1/m1)
            let t = pow(min(1,linear*gain),m1)
            table[j] = Float(pow((c1+c2*t)/(1+c3*t),m2))
        }
        lastLookup = (ev, buffer)
        return buffer
    }

    func submit(_ input: CVPixelBuffer, ev: Int, completion: @escaping (CVPixelBuffer?) -> Void) throws {
        guard ev != 0 else { completion(input); return }
        guard (-200...100).contains(ev),
              CVPixelBufferGetPixelFormatType(input) == kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange,
              CVPixelBufferGetPlaneCount(input) == 2 else { throw Failure.invalidFrame }
        var destination: CVPixelBuffer?
        guard CVPixelBufferPoolCreatePixelBuffer(nil, pool, &destination) == kCVReturnSuccess,
              let output = destination else { throw Failure.allocation }
        guard CVPixelBufferGetWidth(input) == CVPixelBufferGetWidth(output),
              CVPixelBufferGetHeight(input) == CVPixelBufferGetHeight(output)
        else { throw Failure.invalidFrame }
        // Content light metadata from the original signal is no longer valid.
        CVBufferSetAttachment(output, kCVImageBufferColorPrimariesKey, kCVImageBufferColorPrimaries_ITU_R_2020, .shouldPropagate)
        CVBufferSetAttachment(output, kCVImageBufferTransferFunctionKey, kCVImageBufferTransferFunction_SMPTE_ST_2084_PQ, .shouldPropagate)
        CVBufferSetAttachment(output, kCVImageBufferYCbCrMatrixKey, kCVImageBufferYCbCrMatrix_ITU_R_2020, .shouldPropagate)

        var wrappers = [CVMetalTexture]()
        var planes = [MTLTexture]()
        for (index, image) in [input, input, output, output].enumerated() {
            let plane = index % 2
            let usage: MTLTextureUsage = index < 2 ? .shaderRead : .shaderWrite
            let attributes = [kCVMetalTextureUsage: usage.rawValue] as CFDictionary
            var wrapper: CVMetalTexture?
            guard CVMetalTextureCacheCreateTextureFromImage(nil, cache, image, attributes,
                plane == 0 ? .r16Unorm : .rg16Unorm, CVPixelBufferGetWidthOfPlane(image, plane),
                CVPixelBufferGetHeightOfPlane(image, plane), plane, &wrapper) == kCVReturnSuccess,
                let wrapper, let texture = CVMetalTextureGetTexture(wrapper) else { throw Failure.unsupported }
            wrappers.append(wrapper)
            planes.append(texture)
        }
        let table = try lookup(ev)
        guard let buffer = queue.makeCommandBuffer(), let encoder = buffer.makeComputeCommandEncoder()
        else { throw Failure.command }
        encoder.setComputePipelineState(pipeline)
        encoder.setBuffer(table, offset: 0, index: 0)
        for (index, texture) in planes.enumerated() { encoder.setTexture(texture, index: index) }
        encoder.dispatchThreads(MTLSize(width: CVPixelBufferGetWidthOfPlane(output, 1),
            height: CVPixelBufferGetHeightOfPlane(output, 1), depth: 1),
            threadsPerThreadgroup: MTLSize(width: 16, height: 8, depth: 1))
        encoder.endEncoding()
        buffer.addCompletedHandler { [input, output, wrappers, table] command in
            withExtendedLifetime((input, wrappers, table)) {
                completion(command.status == .completed ? output : nil)
            }
        }
        buffer.commit()
    }
}
