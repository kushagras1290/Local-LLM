// Test-only generator for deterministic media fixtures: a video of text slides (optionally with
// a sound track and a caption track), a PNG of text, and a PDF with text and scanned pages.
//
//   media-fixture video OUT.mov SPEC.json
//   media-fixture image OUT.png LINE...
//   media-fixture pdf OUT.pdf SPEC.json

import AVFoundation
import CoreGraphics
import CoreText
import Foundation
import ImageIO
import UniformTypeIdentifiers

struct Slide: Decodable {
    let lines: [String]
    let seconds: Double
}

struct Caption: Decodable {
    let start: Double
    let end: Double
    let text: String
}

struct VideoSpec: Decodable {
    let width: Int
    let height: Int
    let fps: Int
    let slides: [Slide]
    let audio: String?
    let captions: [Caption]?
}

struct Page: Decodable {
    let text: [String]?
    let scan: [String]?
}

struct PdfSpec: Decodable {
    let title: String?
    let pages: [Page]
}

func stop(_ message: String) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(1)
}

/// Black text on white, top-down, in a flipped CoreGraphics context.
func draw(_ lines: [String], in context: CGContext, width: Int, height: Int, size: CGFloat) {
    context.setFillColor(CGColor(red: 1, green: 1, blue: 1, alpha: 1))
    context.fill(CGRect(x: 0, y: 0, width: width, height: height))
    let font = CTFontCreateWithName("Menlo" as CFString, size, nil)
    let attributes: [NSAttributedString.Key: Any] = [
        NSAttributedString.Key(kCTFontAttributeName as String): font,
        NSAttributedString.Key(kCTForegroundColorAttributeName as String): CGColor(
            red: 0, green: 0, blue: 0, alpha: 1),
    ]
    var baseline = CGFloat(height) - size * 2
    for text in lines {
        let line = CTLineCreateWithAttributedString(NSAttributedString(string: text, attributes: attributes))
        context.textPosition = CGPoint(x: size, y: baseline)
        CTLineDraw(line, context)
        baseline -= size * 1.6
    }
}

func picture(_ lines: [String], width: Int, height: Int, size: CGFloat) -> CGImage {
    guard
        let context = CGContext(
            data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: 0,
            space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.noneSkipFirst.rawValue),
        let image = { () -> CGImage? in
            draw(lines, in: context, width: width, height: height, size: size)
            return context.makeImage()
        }()
    else { stop("cannot draw") }
    return image
}

func pixelBuffer(_ image: CGImage) -> CVReadOnlyPixelBuffer {
    var created: CVPixelBuffer?
    let options = [kCVPixelBufferCGBitmapContextCompatibilityKey: true] as CFDictionary
    CVPixelBufferCreate(nil, image.width, image.height, kCVPixelFormatType_32ARGB, options, &created)
    guard let buffer = created else { stop("cannot create a pixel buffer") }
    CVPixelBufferLockBaseAddress(buffer, [])
    let context = CGContext(
        data: CVPixelBufferGetBaseAddress(buffer), width: image.width, height: image.height,
        bitsPerComponent: 8, bytesPerRow: CVPixelBufferGetBytesPerRow(buffer),
        space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.noneSkipFirst.rawValue)
    context?.draw(image, in: CGRect(x: 0, y: 0, width: image.width, height: image.height))
    CVPixelBufferUnlockBaseAddress(buffer, [])
    return CVReadOnlyPixelBuffer(unsafeBuffer: buffer)
}

@MainActor
func makeVideo(_ out: String, _ spec: VideoSpec) async throws {
    let url = URL(fileURLWithPath: out)
    try? FileManager.default.removeItem(at: url)
    let writer = try AVAssetWriter(outputURL: url, fileType: .mov)
    let video = AVAssetWriterInput(
        mediaType: .video,
        outputSettings: [
            AVVideoCodecKey: AVVideoCodecType.h264.rawValue,
            AVVideoWidthKey: spec.width,
            AVVideoHeightKey: spec.height,
        ])
    let frames = writer.inputPixelBufferReceiver(for: video, pixelBufferAttributes: nil)
    var sound: (AVAssetWriterInput.SampleBufferReceiver, AVAssetReader, AVAssetReaderOutput.Provider<CMReadySampleBuffer<CMSampleBuffer.DynamicContent>>)?
    if let path = spec.audio {
        let asset = AVURLAsset(url: URL(fileURLWithPath: path))
        guard let track = try await asset.loadTracks(withMediaType: .audio).first else {
            stop("the audio file has no track")
        }
        let reader = try AVAssetReader(asset: asset)
        let output = AVAssetReaderTrackOutput(
            track: track,
            outputSettings: [
                AVFormatIDKey: kAudioFormatLinearPCM, AVLinearPCMBitDepthKey: 16,
                AVLinearPCMIsFloatKey: false, AVLinearPCMIsBigEndianKey: false,
                AVLinearPCMIsNonInterleaved: false,
            ])
        let provider = reader.outputProvider(for: output)
        let input = AVAssetWriterInput(
            mediaType: .audio,
            outputSettings: [
                AVFormatIDKey: kAudioFormatMPEG4AAC, AVSampleRateKey: 44100,
                AVNumberOfChannelsKey: 1, AVEncoderBitRateKey: 96000,
            ])
        sound = (writer.inputReceiver(for: input), reader, provider)
    }
    var captions: AVAssetWriterInput.CaptionReceiver?
    if spec.captions != nil {
        let input = AVAssetWriterInput(mediaType: .closedCaption, outputSettings: nil)
        captions = writer.inputCaptionReceiver(for: input)
    }
    try writer.start()
    writer.startSession(atSourceTime: .zero)
    // The writer interleaves tracks, so each one is fed by its own task.
    let pictures = Task { @MainActor in
        var frame = 0
        for slide in spec.slides {
            let buffer = pixelBuffer(
                picture(slide.lines, width: spec.width, height: spec.height, size: CGFloat(spec.height) / 12))
            for _ in 0..<Int(slide.seconds * Double(spec.fps)) {
                let time = CMTime(value: CMTimeValue(frame), timescale: CMTimeScale(spec.fps))
                try await frames.append(buffer, with: time)
                frame += 1
            }
        }
        frames.finish()
    }
    let speech = Task { @MainActor in
        guard let (receiver, reader, provider) = sound else { return }
        try reader.start()
        while let sample = try await provider.next() {
            try await receiver.append(sample)
        }
        receiver.finish()
    }
    let words = Task { @MainActor in
        guard let captions else { return }
        for caption in spec.captions ?? [] {
            let range = CMTimeRange(
                start: CMTime(seconds: caption.start, preferredTimescale: 1000),
                end: CMTime(seconds: caption.end, preferredTimescale: 1000))
            try await captions.append(AVCaption(caption.text, timeRange: range))
        }
        captions.finish()
    }
    try await pictures.value
    try await speech.value
    try await words.value
    await writer.finishWriting()
    if writer.status != .completed {
        stop("writing failed: \(String(describing: writer.error))")
    }
}

func makeImage(_ out: String, _ lines: [String]) {
    let image = picture(lines, width: 900, height: 80 + 60 * lines.count, size: 34)
    let url = URL(fileURLWithPath: out) as CFURL
    guard let target = CGImageDestinationCreateWithURL(url, UTType.png.identifier as CFString, 1, nil)
    else { stop("cannot create the image") }
    CGImageDestinationAddImage(target, image, nil)
    if !CGImageDestinationFinalize(target) { stop("cannot write the image") }
}

func makePdf(_ out: String, _ spec: PdfSpec) {
    var box = CGRect(x: 0, y: 0, width: 612, height: 792)
    var information: [CFString: Any] = [:]
    if let title = spec.title { information[kCGPDFContextTitle] = title }
    guard
        let context = CGContext(
            URL(fileURLWithPath: out) as CFURL, mediaBox: &box, information as CFDictionary)
    else { stop("cannot create the PDF") }
    for page in spec.pages {
        context.beginPDFPage(nil)
        if let lines = page.text {
            draw(lines, in: context, width: 612, height: 792, size: 14)
        } else if let lines = page.scan {
            // A picture of text: the page has no text layer, like a scan.
            context.draw(picture(lines, width: 1224, height: 1584, size: 30), in: box)
        }
        context.endPDFPage()
    }
    context.closePDF()
}

let arguments = CommandLine.arguments
guard arguments.count >= 4 else { stop("usage: media-fixture video|image|pdf OUT ...") }
do {
    switch arguments[1] {
    case "video":
        let data = try Data(contentsOf: URL(fileURLWithPath: arguments[3]))
        try await makeVideo(arguments[2], JSONDecoder().decode(VideoSpec.self, from: data))
    case "image":
        makeImage(arguments[2], Array(arguments[3...]))
    case "pdf":
        let data = try Data(contentsOf: URL(fileURLWithPath: arguments[3]))
        makePdf(arguments[2], try JSONDecoder().decode(PdfSpec.self, from: data))
    default:
        stop("unknown command")
    }
} catch {
    stop("failed: \(error)")
}
