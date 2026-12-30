// Captions stored inside the container (closed captions or a subtitle track), with their times.

import AVFoundation
import Foundation

let captionKinds: [AVMediaType] = [.closedCaption, .subtitle, .text]

@MainActor
func readCaptions(_ arguments: Arguments) async throws -> [String: Any] {
    let maxCues = try arguments.integer("max-cues", default: 20000, in: 1...1_000_000)
    let writer = try LineWriter(path: arguments.text("out"))
    let asset = try await openAsset(arguments.path)
    var chosen: AVAssetTrack?
    for kind in captionKinds where chosen == nil {
        chosen = try await asset.loadTracks(withMediaType: kind).first
    }
    guard let track = chosen else {
        throw Failure(code: "NO_CAPTIONS", message: "the file has no caption track")
    }
    let reader = try AVAssetReader(asset: asset)
    let output = AVAssetReaderTrackOutput(track: track, outputSettings: nil)
    guard reader.canAdd(output) else {
        throw Failure(code: "CAPTIONS_UNREADABLE", message: "this caption format cannot be read")
    }
    let provider = reader.outputCaptionProvider(for: output)
    do {
        try reader.start()
    } catch {
        throw Failure(code: "CAPTIONS_UNREADABLE", message: "this caption format cannot be read")
    }
    var cues = 0
    var complete = true
    do {
        reading: while let group = try await provider.next() {
            for caption in provider.captionsNotPresentInPreviousGroups(in: group) {
                let text = caption.text.trimmingCharacters(in: .whitespacesAndNewlines)
                guard !text.isEmpty else { continue }
                if cues >= maxCues {
                    complete = false
                    break reading
                }
                cues += 1
                writer.write([
                    "start_ms": milliseconds(caption.timeRange.start.seconds),
                    "end_ms": milliseconds(caption.timeRange.end.seconds),
                    "text": text,
                ])
            }
        }
    } catch {
        throw Failure(code: "CAPTIONS_UNREADABLE", message: "the caption track stopped decoding")
    }
    var summary: [String: Any] = [
        "cues": cues,
        "complete": complete,
        "codec": "",
        "kind": track.mediaType.rawValue,
    ]
    if let format = try await track.load(.formatDescriptions).first {
        summary["codec"] = fourCharacters(CMFormatDescriptionGetMediaSubType(format))
    }
    if let language = try await track.load(.extendedLanguageTag) {
        summary["language"] = language
    }
    return summary
}
