import AVFoundation
import Speech

struct HelperError: Error {
    let code: String
    let message: String
}

/// Energy-based voice activity detection. It works in audio time, not wall time, so a file fed
/// faster than real time is cut into utterances exactly as a microphone would be.
struct VoiceActivity {
    enum Edge {
        case none
        case started(at: Double)
        case ended(start: Double, end: Double)
    }

    static let floorDb = -50.0
    static let marginDb = 12.0
    static let quietestDb = -90.0
    static let onsetSeconds = 0.10
    /// While SUAR itself is talking, a longer run of speech is needed before it counts.
    static let guardedOnsetSeconds = 0.25
    static let longestUtteranceSeconds = 30.0

    let silenceSeconds: Double
    private(set) var speaking = false
    private var noiseDb = -70.0
    private var loudRun = 0.0
    private var quietRun = 0.0
    private var startedAt = 0.0
    private var lastVoice = 0.0

    init(silenceSeconds: Double) {
        self.silenceSeconds = silenceSeconds
    }

    mutating func reset() {
        speaking = false
        loudRun = 0
        quietRun = 0
    }

    mutating func update(levelDb: Double, start: Double, duration: Double, guarded: Bool) -> Edge {
        let loud = levelDb > max(Self.floorDb, noiseDb + Self.marginDb)
        let end = start + duration
        if !speaking {
            guard loud else {
                loudRun = 0
                noiseDb = max(Self.quietestDb, noiseDb * 0.95 + levelDb * 0.05)
                return .none
            }
            loudRun += duration
            guard loudRun >= (guarded ? Self.guardedOnsetSeconds : Self.onsetSeconds) else { return .none }
            speaking = true
            startedAt = end - loudRun
            lastVoice = end
            quietRun = 0
            return .started(at: startedAt)
        }
        if loud {
            quietRun = 0
            lastVoice = end
        } else {
            quietRun += duration
        }
        guard quietRun >= silenceSeconds || end - startedAt >= Self.longestUtteranceSeconds else { return .none }
        reset()
        return .ended(start: startedAt, end: lastVoice)
    }
}

/// Takes raw audio buffers on the capture thread (or the file reader thread, never both), measures
/// their level and hands them to the recogniser. One caller at a time, so it needs no lock.
final class Feed: @unchecked Sendable {
    typealias Level = @Sendable (_ levelDb: Double, _ start: Double, _ duration: Double) -> Void
    static let reformatGapSeconds = 0.05

    private let format: AVAudioFormat
    private var converter: AnalyzerInputConverter
    private let input: AsyncStream<AnalyzerInput>.Continuation
    private let onLevel: Level
    private let onFailure: @Sendable (String) -> Void
    /// Audio time is counted in whole frames per format, so buffers never overlap by rounding.
    private var position = 0.0
    private var epochStart = 0.0
    private var epochFrames: Int64 = 0
    private var rate = 0.0

    init(
        format: AVAudioFormat, input: AsyncStream<AnalyzerInput>.Continuation,
        onLevel: @escaping Level, onFailure: @escaping @Sendable (String) -> Void
    ) {
        self.format = format
        self.converter = AnalyzerInputConverter(analyzerFormat: format)
        self.input = input
        self.onLevel = onLevel
        self.onFailure = onFailure
    }

    func push(_ buffer: AVAudioPCMBuffer) {
        guard buffer.frameLength > 0, let mono = Self.firstChannel(buffer) else { return }
        if mono.format.sampleRate != rate {
            rate = mono.format.sampleRate
            epochStart = position
            epochFrames = 0
        }
        let start = position
        let time = AVAudioTime(sampleTime: Int64((epochStart * rate).rounded(.up)) + epochFrames, atRate: rate)
        do {
            for converted in try converter.convert(mono, at: time) { input.yield(converted) }
        } catch {
            onFailure("audio conversion failed: \(error.localizedDescription)")
            return
        }
        epochFrames += Int64(mono.frameLength)
        position = epochStart + Double(epochFrames) / rate
        onLevel(Self.levelDb(mono), start, position - start)
    }

    /// The source is about to deliver a different format. Call only while no tap is installed.
    /// The new converter continues the same timeline after a short gap.
    func reformat() {
        if let rest = try? converter.flush() {
            for converted in rest { input.yield(converted) }
        }
        converter = AnalyzerInputConverter(analyzerFormat: format)
        position += Self.reformatGapSeconds
        rate = 0
    }

    func finish() {
        if let rest = try? converter.flush() {
            for converted in rest { input.yield(converted) }
        }
        input.finish()
    }

    /// Voice processing can deliver several channels; channel 0 is the processed microphone.
    private static func firstChannel(_ buffer: AVAudioPCMBuffer) -> AVAudioPCMBuffer? {
        let format = buffer.format
        guard format.channelCount > 1, !format.isInterleaved, let source = buffer.floatChannelData,
            let mono = AVAudioFormat(
                commonFormat: .pcmFormatFloat32, sampleRate: format.sampleRate, channels: 1, interleaved: false),
            let copy = AVAudioPCMBuffer(pcmFormat: mono, frameCapacity: buffer.frameLength),
            let target = copy.floatChannelData
        else { return buffer }
        copy.frameLength = buffer.frameLength
        target[0].update(from: source[0], count: Int(buffer.frameLength))
        return copy
    }

    private static func levelDb(_ buffer: AVAudioPCMBuffer) -> Double {
        let count = Int(buffer.frameLength)
        var sum = 0.0
        if let samples = buffer.floatChannelData {
            for index in 0..<count { sum += Double(samples[0][index]) * Double(samples[0][index]) }
        } else if let samples = buffer.int16ChannelData {
            for index in 0..<count {
                let value = Double(samples[0][index]) / 32768
                sum += value * value
            }
        } else {
            return VoiceActivity.quietestDb
        }
        let rms = (sum / Double(max(count, 1))).squareRoot()
        return rms > 0 ? max(VoiceActivity.quietestDb, 20 * log10(rms)) : VoiceActivity.quietestDb
    }
}

/// Speech to text with Apple's on-device SpeechTranscriber. There is no server path in this file:
/// the legacy recogniser that can send audio to Apple is never created.
@MainActor
final class Recognizer {
    private struct Segment {
        let start: Double
        let end: Double
        let text: String
    }

    static let settleSeconds = 2.0
    static let segmentLimit = 200
    /// Finalise a little past the last voiced audio, still inside the closing silence.
    static let tailSeconds = 0.2
    static let staleSeconds = 0.5

    let locale: String
    let format: AVAudioFormat
    let input: AsyncStream<AnalyzerInput>.Continuation
    var onVolatile: (() -> Void)?
    var onFailure: ((String) -> Void)?

    private let transcriber: SpeechTranscriber
    private let analyzer: SpeechAnalyzer
    private let stream: AsyncStream<AnalyzerInput>
    private var finals: [Segment] = []
    private var volatile: Segment?
    private var tasks: [Task<Void, Never>] = []

    static func make(locale identifier: String) async throws -> Recognizer {
        guard SpeechTranscriber.isAvailable else {
            throw HelperError(code: "SPEECH_UNAVAILABLE", message: "on-device speech recognition is not available on this Mac")
        }
        guard let locale = await SpeechTranscriber.supportedLocale(equivalentTo: Locale(identifier: identifier)) else {
            throw HelperError(code: "SPEECH_LOCALE_UNSUPPORTED", message: "no on-device speech model exists for \(identifier)")
        }
        guard await SpeechTranscriber.installedLocales.contains(where: { $0.identifier == locale.identifier }) else {
            throw HelperError(
                code: "SPEECH_MODEL_MISSING",
                message: "the on-device speech model for \(locale.identifier) is not installed")
        }
        let transcriber = SpeechTranscriber(
            locale: locale, transcriptionOptions: [], reportingOptions: [.volatileResults, .fastResults],
            attributeOptions: [])
        guard let format = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: [transcriber]) else {
            throw HelperError(code: "SPEECH_UNAVAILABLE", message: "the speech model reported no usable audio format")
        }
        return Recognizer(locale: locale.identifier, format: format, transcriber: transcriber)
    }

    private init(locale: String, format: AVAudioFormat, transcriber: SpeechTranscriber) {
        self.locale = locale
        self.format = format
        self.transcriber = transcriber
        self.analyzer = SpeechAnalyzer(modules: [transcriber])
        (self.stream, self.input) = AsyncStream.makeStream(of: AnalyzerInput.self)
    }

    func start() {
        let analyzer = self.analyzer
        let stream = self.stream
        let transcriber = self.transcriber
        tasks.append(
            Task { [weak self] in
                do {
                    if let last = try await analyzer.analyzeSequence(stream) {
                        try await analyzer.finalizeAndFinish(through: last)
                    } else {
                        await analyzer.cancelAndFinishNow()
                    }
                } catch is CancellationError {
                } catch {
                    self?.onFailure?("speech analysis failed: \(error.localizedDescription)")
                }
            })
        tasks.append(
            Task { [weak self] in
                do {
                    for try await result in transcriber.results {
                        let segment = Segment(
                            start: result.range.start.seconds, end: result.range.end.seconds,
                            text: String(result.text.characters))
                        self?.received(segment, final: result.isFinal)
                    }
                } catch is CancellationError {
                } catch {
                    self?.onFailure?("speech results failed: \(error.localizedDescription)")
                }
            })
    }

    func stop() {
        input.finish()
        for task in tasks { task.cancel() }
    }

    private func received(_ segment: Segment, final: Bool) {
        if final {
            volatile = nil
            finals.append(segment)
            if finals.count > Self.segmentLimit { finals.removeFirst(finals.count - Self.segmentLimit) }
        } else {
            volatile = segment
            onVolatile?()
        }
    }

    /// An utterance begins: forget text that ended before it (noise, or SUAR's own voice).
    func begin(at start: Double) {
        finals.removeAll { $0.end < start - Self.staleSeconds }
    }

    /// What has been heard so far in this utterance, including words that may still change.
    var hypothesis: String {
        Self.clean(finals.map(\.text) + [volatile?.text ?? ""])
    }

    /// Asks the recogniser to commit everything up to the end of the utterance, then returns it.
    /// Text that starts after `end` stays for the next utterance.
    func transcript(endingAt end: Double) async -> String {
        try? await analyzer.finalize(through: CMTime(seconds: end + Self.tailSeconds, preferredTimescale: 16000))
        let deadline = ProcessInfo.processInfo.systemUptime + Self.settleSeconds
        repeat {
            try? await Task.sleep(for: .milliseconds(30))
        } while (volatile.map { $0.start < end } ?? false) && ProcessInfo.processInfo.systemUptime < deadline
        let heard = finals.filter { $0.start < end }
        finals.removeAll { $0.start < end }
        return Self.clean(heard.map(\.text))
    }

    /// The recogniser sometimes opens a segment with the previous sentence's full stop.
    private static func clean(_ parts: [String]) -> String {
        let joined = parts.joined(separator: " ").split(whereSeparator: \.isWhitespace).joined(separator: " ")
        return String(joined.drop { $0.isPunctuation || $0.isWhitespace })
    }
}
