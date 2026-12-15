import Foundation
import VideoToolbox

// Standalone encoder capability probe. No window discovery, AppKit, capture or input.
var report: [String: Any] = ["width": 2622, "height": 1206, "require_hardware": true,
    "low_latency_rate_control": true, "profile": "H264_High_AutoLevel"]
var session: VTCompressionSession?
let specification = [kVTVideoEncoderSpecification_RequireHardwareAcceleratedVideoEncoder: true,
    kVTVideoEncoderSpecification_EnableLowLatencyRateControl: true] as CFDictionary
let created = VTCompressionSessionCreate(allocator: kCFAllocatorDefault, width: 2622, height: 1206,
    codecType: kCMVideoCodecType_H264, encoderSpecification: specification, imageBufferAttributes: nil,
    compressedDataAllocator: nil, outputCallback: nil, refcon: nil, compressionSessionOut: &session)
report["create_status"] = created
if let session {
    defer { VTCompressionSessionInvalidate(session) }
    let properties: [(CFString, CFTypeRef)] = [
        (kVTCompressionPropertyKey_RealTime, kCFBooleanTrue),
        (kVTCompressionPropertyKey_AllowFrameReordering, kCFBooleanFalse),
        (kVTCompressionPropertyKey_ProfileLevel, kVTProfileLevel_H264_High_AutoLevel),
        (kVTCompressionPropertyKey_ExpectedFrameRate, NSNumber(value: 60)),
        (kVTCompressionPropertyKey_AverageBitRate, NSNumber(value: 12_000_000)),
        (kVTCompressionPropertyKey_MaxFrameDelayCount, NSNumber(value: 0))
    ]
    var results: [String: Int32] = [:]
    for (key, value) in properties { results[key as String] = VTSessionSetProperty(session, key: key, value: value) }
    report["set_statuses"] = results
    report["prepare_status"] = VTCompressionSessionPrepareToEncodeFrames(session)
    var supported: CFDictionary?
    report["supported_dictionary_status"] = VTSessionCopySupportedPropertyDictionary(session, supportedPropertyDictionaryOut: &supported)
    let dictionary = supported as? [String: Any] ?? [:]
    report["hardware_getter_listed"] = dictionary[kVTCompressionPropertyKey_UsingHardwareAcceleratedVideoEncoder as String] != nil
    report["max_frame_delay_listed"] = dictionary[kVTCompressionPropertyKey_MaxFrameDelayCount as String] != nil
    var hardware: Unmanaged<CFTypeRef>?
    report["hardware_getter_status"] = VTSessionCopyProperty(session,
        key: kVTCompressionPropertyKey_UsingHardwareAcceleratedVideoEncoder,
        allocator: kCFAllocatorDefault, valueOut: &hardware)
    if let hardware { report["hardware_getter_value"] = hardware.takeRetainedValue() }
}
let data = try JSONSerialization.data(withJSONObject: report, options: [.sortedKeys, .prettyPrinted])
FileHandle.standardOutput.write(data + Data([10]))
exit(created == noErr ? 0 : 1)
