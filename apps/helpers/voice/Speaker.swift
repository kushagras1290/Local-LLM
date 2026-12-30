import AVFoundation

/// Speaks queued sentences with the system synthesiser. Each sentence reports its own start and
/// finish, so the supervisor can stream a reply and knows exactly what was cut off.
@MainActor
final class Speaker: NSObject {
    private let synthesizer = AVSpeechSynthesizer()
    private let volume: Float
    private let rate: Float?
    private let voice: AVSpeechSynthesisVoice?
    private var queued: [(utterance: AVSpeechUtterance, id: String)] = []
    var onEvent: ((_ event: String, _ fields: [String: Any]) -> Void)?

    init(volume: Float, rate: Float?, voice identifier: String?, locale: String) {
        self.volume = volume
        self.rate = rate
        self.voice = identifier.flatMap(AVSpeechSynthesisVoice.init(identifier:))
            ?? AVSpeechSynthesisVoice(language: locale.replacingOccurrences(of: "_", with: "-"))
        super.init()
        synthesizer.delegate = self
    }

    var isSpeaking: Bool { !queued.isEmpty }

    func speak(id: String, text: String) {
        let utterance = AVSpeechUtterance(string: text)
        utterance.volume = volume
        utterance.voice = voice
        if let rate {
            let low = AVSpeechUtteranceMinimumSpeechRate
            utterance.rate = low + rate * (AVSpeechUtteranceMaximumSpeechRate - low)
        }
        queued.append((utterance, id))
        synthesizer.speak(utterance)
    }

    /// Stops at once and drops everything queued. Returns whether anything was cut off.
    @discardableResult
    func stop(reason: String) -> Bool {
        guard isSpeaking else { return false }
        let dropped = queued
        queued.removeAll()
        synthesizer.stopSpeaking(at: .immediate)
        for item in dropped {
            onEvent?("speak_finished", ["id": item.id, "completed": false, "reason": reason])
        }
        return true
    }

    private func started(_ key: ObjectIdentifier) {
        guard let item = queued.first(where: { ObjectIdentifier($0.utterance) == key }) else { return }
        onEvent?("speak_started", ["id": item.id])
    }

    private func finished(_ key: ObjectIdentifier) {
        // After stop() the queue is already empty, so a late callback reports nothing twice.
        guard let index = queued.firstIndex(where: { ObjectIdentifier($0.utterance) == key }) else { return }
        let item = queued.remove(at: index)
        onEvent?("speak_finished", ["id": item.id, "completed": true])
    }
}

extension Speaker: AVSpeechSynthesizerDelegate {
    nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didStart utterance: AVSpeechUtterance) {
        let key = ObjectIdentifier(utterance)
        DispatchQueue.main.async { MainActor.assumeIsolated { self.started(key) } }
    }

    nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
        let key = ObjectIdentifier(utterance)
        DispatchQueue.main.async { MainActor.assumeIsolated { self.finished(key) } }
    }

    nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
        let key = ObjectIdentifier(utterance)
        DispatchQueue.main.async { MainActor.assumeIsolated { self.finished(key) } }
    }
}
