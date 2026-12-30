// Frame sampling for video: one frame per interval, recognised only when the picture changed.
//
// Frames stay in memory and are never written to disk. What is reported is the text Vision
// read from each distinct picture, when it was on screen, and a digest of the pixels.

import AVFoundation
import CoreGraphics
import Foundation

let signatureWidth = 64
let signatureHeight = 36
let cellChange = 14
let changedShare = 0.004

func pictureChanged(_ first: [UInt8], _ second: [UInt8]) -> Bool {
    var changed = 0
    for index in 0..<min(first.count, second.count)
    where abs(Int(first[index]) - Int(second[index])) > cellChange {
        changed += 1
    }
    return Double(changed) > changedShare * Double(first.count)
}

@MainActor
func sampleFrames(_ arguments: Arguments) async throws -> [String: Any] {
    let startMs = try arguments.integer("start-ms", default: 0, in: 0...Int(Int32.max))
    let intervalMs = try arguments.integer("interval-ms", default: 2000, in: 100...600_000)
    let maxScenes = try arguments.integer("max-scenes", default: 120, in: 1...10_000)
    let maxSide = try arguments.integer("max-side", default: 1920, in: 64...8192)
    let languages = (arguments.text("languages") ?? "").split(separator: ",").map(String.init)
    let writer = try LineWriter(path: arguments.text("out"))
    let asset = try await openAsset(arguments.path)
    guard let track = try await asset.loadTracks(withMediaType: .video).first else {
        throw Failure(code: "NO_VIDEO", message: "the file has no video track")
    }
    let totalMs = milliseconds(try await asset.load(.duration).seconds)
    let size = try await track.load(.naturalSize)
    let generator = AVAssetImageGenerator(asset: asset)
    generator.appliesPreferredTrackTransform = true
    generator.maximumSize = CGSize(width: maxSide, height: maxSide)
    let tolerance = CMTime(value: CMTimeValue(intervalMs / 4), timescale: 1000)
    generator.requestedTimeToleranceBefore = tolerance
    generator.requestedTimeToleranceAfter = tolerance

    var previous: [UInt8]?
    var open: [String: Any]?
    var scenes = 0
    var sampled = 0
    var unreadable = 0
    var position = startMs
    var stopped: String?
    while position < totalMs {
        if tooHot() {
            stopped = "THERMAL"
            break
        }
        let time = CMTime(value: CMTimeValue(position), timescale: 1000)
        let image: CGImage
        do {
            image = try await generator.image(at: time).image
        } catch {
            // A damaged stretch is skipped and counted, not guessed at.
            unreadable += 1
            position += intervalMs
            continue
        }
        sampled += 1
        guard let signature = bitmap(of: image, width: signatureWidth, height: signatureHeight, gray: true)
        else {
            throw Failure(code: "CORRUPT_MEDIA", message: "a frame could not be drawn")
        }
        if let last = previous, !pictureChanged(last, signature) {
            open?["end_ms"] = min(totalMs, position + intervalMs)
        } else {
            if let finished = open { writer.write(finished) }
            if scenes >= maxScenes {
                open = nil
                stopped = "FRAME_BUDGET"
                break
            }
            scenes += 1
            open = [
                "scene": scenes,
                "start_ms": position,
                "end_ms": min(totalMs, position + intervalMs),
                "width": image.width,
                "height": image.height,
                "digest": digest(of: image),
                "lines": try recognizeText(in: image, languages: languages),
            ]
            previous = signature
        }
        position += intervalMs
        writer.write(["progress_ms": min(position, totalMs)])
    }
    if let finished = open { writer.write(finished) }
    var summary: [String: Any] = [
        "scenes": scenes,
        "sampled": sampled,
        "unreadable": unreadable,
        "covered_ms": stopped == nil ? totalMs : position,
        "duration_ms": totalMs,
        "complete": stopped == nil,
        "width": Int(abs(size.width)),
        "height": Int(abs(size.height)),
        "interval_ms": intervalMs,
    ]
    if let stopped { summary["stopped"] = stopped }
    return summary
}
