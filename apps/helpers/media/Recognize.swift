// Text recognition with Vision, on this Mac. Returns exactly the text that was observed.

import CoreGraphics
import CryptoKit
import Foundation
import ImageIO
import Vision

/// Lines in reading order. Boxes are normalized to the image, origin at the top left.
func recognizeText(in image: CGImage, languages: [String]) throws -> [[String: Any]] {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = false
    if !languages.isEmpty { request.recognitionLanguages = languages }
    do {
        try VNImageRequestHandler(cgImage: image, options: [:]).perform([request])
    } catch {
        throw Failure(code: "OCR_FAILED", message: "text recognition failed for this image")
    }
    var lines: [(Double, Double, [String: Any])] = []
    for observation in request.results ?? [] {
        guard let best = observation.topCandidates(1).first else { continue }
        let text = best.string.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { continue }
        let box = observation.boundingBox
        let top = 1.0 - Double(box.maxY)
        let rounded = [Double(box.minX), top, Double(box.width), Double(box.height)].map {
            ($0 * 10000).rounded() / 10000
        }
        lines.append(
            (top, Double(box.minX), ["text": text, "confidence": Double(best.confidence), "box": rounded]))
    }
    // Rows first, then left to right within a row.
    lines.sort { first, second in
        abs(first.0 - second.0) > 0.012 ? first.0 < second.0 : first.1 < second.1
    }
    return lines.map { $0.2 }
}

/// Draws into a known pixel layout so that digests and signatures are comparable.
func bitmap(of image: CGImage, width: Int, height: Int, gray: Bool) -> [UInt8]? {
    let space = gray ? CGColorSpaceCreateDeviceGray() : CGColorSpaceCreateDeviceRGB()
    let info = gray ? CGImageAlphaInfo.none.rawValue : CGImageAlphaInfo.noneSkipLast.rawValue
    var pixels = [UInt8](repeating: 0, count: width * height * (gray ? 1 : 4))
    let drawn = pixels.withUnsafeMutableBytes { raw -> Bool in
        guard
            let context = CGContext(
                data: raw.baseAddress, width: width, height: height, bitsPerComponent: 8,
                bytesPerRow: width * (gray ? 1 : 4), space: space, bitmapInfo: info)
        else { return false }
        context.interpolationQuality = .medium
        context.draw(image, in: CGRect(x: 0, y: 0, width: width, height: height))
        return true
    }
    return drawn ? pixels : nil
}

func digest(of image: CGImage) -> String {
    guard let pixels = bitmap(of: image, width: image.width, height: image.height, gray: false) else {
        return ""
    }
    return SHA256.hash(data: pixels).map { String(format: "%02x", $0) }.joined()
}

/// Decodes a still image no larger than the pixel budget; the header is checked before decoding.
func loadImage(_ path: String, maxPixels: Int) throws -> CGImage {
    let url = URL(fileURLWithPath: path) as CFURL
    guard let source = CGImageSourceCreateWithURL(url, nil), CGImageSourceGetCount(source) > 0,
        let properties = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any],
        let width = properties[kCGImagePropertyPixelWidth] as? Int,
        let height = properties[kCGImagePropertyPixelHeight] as? Int, width > 0, height > 0
    else {
        throw Failure(code: "UNSUPPORTED_IMAGE", message: "not a readable image")
    }
    let (pixels, overflow) = width.multipliedReportingOverflow(by: height)
    guard !overflow, pixels <= maxPixels else {
        throw Failure(code: "IMAGE_TOO_LARGE", message: "\(width)x\(height) is above the pixel budget")
    }
    guard let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
        throw Failure(code: "UNSUPPORTED_IMAGE", message: "the image data is damaged")
    }
    return image
}

@MainActor
func recognizeImage(_ arguments: Arguments) throws -> [String: Any] {
    let maxPixels = try arguments.integer("max-pixels", default: 40_000_000, in: 1...400_000_000)
    let image = try loadImage(arguments.path, maxPixels: maxPixels)
    let languages = (arguments.text("languages") ?? "").split(separator: ",").map(String.init)
    return [
        "width": image.width,
        "height": image.height,
        "digest": digest(of: image),
        "lines": try recognizeText(in: image, languages: languages),
    ]
}
