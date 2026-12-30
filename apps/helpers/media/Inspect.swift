// Container facts from the file header: duration, tracks, caption tracks. Nothing is decoded.

import AVFoundation
import Foundation

@MainActor
func openAsset(_ path: String) async throws -> AVURLAsset {
    let asset = AVURLAsset(url: URL(fileURLWithPath: path))
    do {
        guard try await asset.load(.isReadable) else {
            throw Failure(code: "UNSUPPORTED_MEDIA", message: "AVFoundation cannot read this file")
        }
    } catch let failure as Failure {
        throw failure
    } catch {
        throw Failure(code: "UNSUPPORTED_MEDIA", message: "not a readable audio or video file")
    }
    if try await asset.load(.hasProtectedContent) {
        throw Failure(code: "PROTECTED_MEDIA", message: "the file is copy-protected; it is not read")
    }
    return asset
}

@MainActor
func describe(_ track: AVAssetTrack) async throws -> [String: Any] {
    var entry: [String: Any] = ["id": Int(track.trackID), "kind": track.mediaType.rawValue]
    let formats = try await track.load(.formatDescriptions)
    if let format = formats.first {
        entry["codec"] = fourCharacters(CMFormatDescriptionGetMediaSubType(format))
        if let audio = CMAudioFormatDescriptionGetStreamBasicDescription(format)?.pointee {
            entry["sample_rate"] = Int(audio.mSampleRate)
            entry["channels"] = Int(audio.mChannelsPerFrame)
        }
    }
    if let language = try await track.load(.extendedLanguageTag) {
        entry["language"] = language
    } else if let language = try await track.load(.languageCode) {
        entry["language"] = language
    }
    let range = try await track.load(.timeRange)
    entry["duration_ms"] = milliseconds(range.duration.seconds)
    if track.mediaType == .video {
        let size = try await track.load(.naturalSize)
        entry["width"] = Int(abs(size.width))
        entry["height"] = Int(abs(size.height))
        entry["frames_per_second"] = Double(try await track.load(.nominalFrameRate))
    }
    return entry
}

@MainActor
func inspect(_ arguments: Arguments) async throws -> [String: Any] {
    let asset = try await openAsset(arguments.path)
    let duration = try await asset.load(.duration)
    var tracks: [[String: Any]] = []
    for track in try await asset.load(.tracks) {
        tracks.append(try await describe(track))
    }
    var result: [String: Any] = [
        "duration_ms": milliseconds(duration.seconds),
        "tracks": tracks,
    ]
    for item in try await asset.load(.commonMetadata) where item.commonKey == .commonKeyTitle {
        if let title = try await item.load(.stringValue) {
            result["title"] = String(title.prefix(300))
        }
    }
    return result
}
