// On-device speech-to-text for one file with SpeechAnalyzer and SpeechTranscriber.
//
// The audio track is pulled straight from the container in small PCM buffers: no temporary
// audio file is written, and nothing leaves this process. Model assets are never downloaded
// here; a language that is not installed is reported as missing.

import AVFoundation
import Foundation
import Speech

/// Pull-based source: the analyzer asks for the next buffer, so memory stays bounded.
final class AudioSource: @unchecked Sendable {
    typealias Samples = CMReadySampleBuffer<CMSampleBuffer.DynamicContent>

    private let reader: AVAssetReader
    private let provider: AVAssetReaderOutput.Provider<Samples>
    private let writer: LineWriter
    private let startMs: Int
    private var seconds = 0.0
    private var reportedMs = 0
    private(set) var stoppedForHeat = false

    init(
        asset: AVAsset, track: AVAssetTrack, format: AVAudioFormat, range: CMTimeRange,
        startMs: Int, writer: LineWriter
    ) throws {
        reader = try AVAssetReader(asset: asset)
        let description = format.streamDescription.pointee
        let settings: [String: Any] = [
            AVFormatIDKey: kAudioFormatLinearPCM,
            AVSampleRateKey: format.sampleRate,
            AVNumberOfChannelsKey: Int(format.channelCount),
            AVLinearPCMBitDepthKey: Int(description.mBitsPerChannel),
            AVLinearPCMIsFloatKey: description.mFormatFlags & kAudioFormatFlagIsFloat != 0,
            AVLinearPCMIsBigEndianKey: false,
            AVLinearPCMIsNonInterleaved: !format.isInterleaved,
        ]
        let output = AVAssetReaderTrackOutput(track: track, outputSettings: settings)
        guard reader.canAdd(output) else {
            throw Failure(code: "UNSUPPORTED_MEDIA", message: "the audio track cannot be decoded")
        }
        provider = reader.outputProvider(for: output)
        reader.timeRange = range
        do {
            try reader.start()
        } catch {
            throw Failure(code: "UNSUPPORTED_MEDIA", message: "the audio track cannot be decoded")
        }
        self.writer = writer
        self.startMs = startMs
    }

    var consumedMs: Int { startMs + milliseconds(seconds) }

    func next() async throws -> AnalyzerInput? {
        if tooHot() {
            stoppedForHeat = true
            reader.cancelReading()
            return nil
        }
        let sample: Samples?
        do {
            sample = try await provider.next()
        } catch {
            throw Failure(code: "CORRUPT_MEDIA", message: "the audio stopped decoding part-way")
        }
        guard let sample else { return nil }
        guard let audio = CMReadySampleBuffer<CMReadOnlyDataBlockBuffer>(sample) else {
            throw Failure(code: "CORRUPT_MEDIA", message: "the audio holds an unreadable buffer")
        }
        seconds += audio.duration.seconds
        if consumedMs - reportedMs >= 5000 {
            reportedMs = consumedMs
            writer.write(["progress_ms": consumedMs])
        }
        return AnalyzerInput(buffer: audio)
    }
}

struct AudioChunks: AsyncSequence, Sendable {
    typealias Element = AnalyzerInput
    let source: AudioSource

    struct Iterator: AsyncIteratorProtocol {
        let source: AudioSource
        mutating func next() async throws -> AnalyzerInput? { try await source.next() }
    }

    func makeAsyncIterator() -> Iterator { Iterator(source: source) }
}

func speechLocale(_ identifier: String) async throws -> Locale {
    guard SpeechTranscriber.isAvailable else {
        throw Failure(code: "SPEECH_UNAVAILABLE", message: "this Mac has no on-device transcriber")
    }
    guard let locale = await SpeechTranscriber.supportedLocale(equivalentTo: Locale(identifier: identifier))
    else {
        throw Failure(code: "SPEECH_LANGUAGE_UNSUPPORTED", message: "no on-device model exists for \(identifier)")
    }
    let installed = await SpeechTranscriber.installedLocales.map { $0.identifier(.bcp47) }
    guard installed.contains(locale.identifier(.bcp47)) else {
        throw Failure(
            code: "SPEECH_MODEL_MISSING",
            message: "the on-device model for \(locale.identifier(.bcp47)) is not installed")
    }
    return locale
}

func speechStatus(_ arguments: Arguments) async -> [String: Any] {
    let installed = await SpeechTranscriber.installedLocales.map { $0.identifier(.bcp47) }.sorted()
    let supported = await SpeechTranscriber.supportedLocales.map { $0.identifier(.bcp47) }.sorted()
    return [
        "available": SpeechTranscriber.isAvailable,
        "engine": "SpeechTranscriber",
        "on_device": true,
        "installed": installed,
        "supported": supported,
    ]
}

/// One finalized result as a JSON line: its time range, text, and per-word times. The buffers
/// carry the file's own time-codes, so the ranges are already on the media timeline.
func segment(_ result: SpeechTranscriber.Result) -> [String: Any]? {
    let text = String(result.text.characters).trimmingCharacters(in: .whitespacesAndNewlines)
    guard !text.isEmpty else { return nil }
    var words: [[String: Any]] = []
    for run in result.text.runs {
        guard let range = run.audioTimeRange else { continue }
        let word = String(result.text[run.range].characters).trimmingCharacters(in: .whitespaces)
        guard !word.isEmpty else { continue }
        var entry: [String: Any] = [
            "start_ms": milliseconds(range.start.seconds),
            "end_ms": milliseconds(range.end.seconds),
            "text": word,
        ]
        if let confidence = run.transcriptionConfidence { entry["confidence"] = confidence }
        words.append(entry)
    }
    return [
        "start_ms": milliseconds(result.range.start.seconds),
        "end_ms": milliseconds(result.range.end.seconds),
        "text": text,
        "words": words,
    ]
}

@MainActor
func transcribe(_ arguments: Arguments) async throws -> [String: Any] {
    let startMs = try arguments.integer("start-ms", default: 0, in: 0...Int(Int32.max))
    let maxMs = try arguments.integer("max-ms", default: Int(Int32.max), in: 1...Int(Int32.max))
    let writer = try LineWriter(path: arguments.text("out"))
    let asset = try await openAsset(arguments.path)
    guard let track = try await asset.loadTracks(withMediaType: .audio).first else {
        throw Failure(code: "NO_AUDIO", message: "the file has no audio track")
    }
    let totalMs = milliseconds(try await asset.load(.duration).seconds)
    guard startMs < totalMs else {
        return ["segments": 0, "covered_ms": totalMs, "duration_ms": totalMs, "complete": true]
    }
    let locale = try await speechLocale(arguments.text("locale") ?? "en-US")
    let transcriber = SpeechTranscriber(
        locale: locale, transcriptionOptions: [], reportingOptions: [],
        attributeOptions: [.audioTimeRange, .transcriptionConfidence])
    guard let format = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: [transcriber]) else {
        throw Failure(code: "SPEECH_MODEL_MISSING", message: "the on-device model is not usable")
    }
    let endMs = min(totalMs, startMs + maxMs)
    let range = CMTimeRange(
        start: CMTime(value: CMTimeValue(startMs), timescale: 1000),
        end: CMTime(value: CMTimeValue(endMs), timescale: 1000))
    let source = try AudioSource(
        asset: asset, track: track, format: format, range: range, startMs: startMs, writer: writer)
    let analyzer = SpeechAnalyzer(modules: [transcriber])
    let collector = Task { () -> (Int, Int) in
        var count = 0
        var covered = startMs
        for try await result in transcriber.results where result.isFinal {
            guard let line = segment(result) else { continue }
            writer.write(line)
            count += 1
            covered = max(covered, line["end_ms"] as? Int ?? covered)
        }
        return (count, covered)
    }
    do {
        if let last = try await analyzer.analyzeSequence(AudioChunks(source: source)) {
            try await analyzer.finalizeAndFinish(through: last)
        } else {
            await analyzer.cancelAndFinishNow()
        }
    } catch let failure as Failure {
        throw failure
    } catch {
        let code = (error as NSError).code
        throw Failure(code: "SPEECH_FAILED", message: "on-device recognition failed (code \(code))")
    }
    let (count, lastEnd) = try await collector.value
    let finished = !source.stoppedForHeat
    // Audio that was read without producing words is covered too: it was silence or noise.
    let covered = finished ? endMs : max(lastEnd, startMs)
    var summary: [String: Any] = [
        "segments": count,
        "covered_ms": covered,
        "duration_ms": totalMs,
        "complete": finished && endMs >= totalMs,
        "locale": locale.identifier(.bcp47),
        "engine": "SpeechTranscriber",
        "on_device": true,
    ]
    if source.stoppedForHeat { summary["stopped"] = "THERMAL" }
    return summary
}
