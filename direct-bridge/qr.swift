import Foundation
import CoreImage
import ImageIO
import UniformTypeIdentifiers

// Local-only QR encoding. No URL is sent to any external QR service.
guard CommandLine.arguments.count == 3,
      let filter = CIFilter(name: "CIQRCodeGenerator") else { exit(2) }
let data = FileHandle.standardInput.readDataToEndOfFile()
filter.setValue(data, forKey: "inputMessage")
filter.setValue("M", forKey: "inputCorrectionLevel")
guard let qr = filter.outputImage else { exit(3) }
let scale = CGFloat(Int(CommandLine.arguments[1]) ?? 8)
let scaled = qr.transformed(by: CGAffineTransform(scaleX: scale, y: scale))
let rect = scaled.extent.insetBy(dx: -4 * scale, dy: -4 * scale)
let white = CIImage(color: CIColor(red: 1, green: 1, blue: 1)).cropped(to: rect)
let result = scaled.composited(over: white)
guard let image = CIContext().createCGImage(result, from: rect),
      let destination = CGImageDestinationCreateWithURL(URL(fileURLWithPath: CommandLine.arguments[2]) as CFURL, UTType.png.identifier as CFString, 1, nil) else { exit(4) }
CGImageDestinationAddImage(destination, image, nil)
guard CGImageDestinationFinalize(destination) else { exit(5) }
