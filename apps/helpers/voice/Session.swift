import AVFoundation
import AppKit
import Speech

/// One voice session: the microphone is open from `ready` until this process exits, and at no
/// other time. Every way out ends the process, so "session over" and "microphone closed" are the
/// same event. The session ends when it is told to, when the supervisor goes away or goes silent,
/// when nothing has been said for too long, and when the Mac sleeps, locks or loses the device.
@MainActor
final class Session {
    static let exitPermission: Int32 = 3
    static let exitEngine: Int32 = 4
    static let watchSeconds = 0.25
    nonisolated static let chunkSeconds = 0.1
    static let sentenceLimit = 2000
    static let restartLimit = 5
    static let restartWindowSeconds = 10.0

    private let options: Options
    private let parent = getppid()
    private let speaker: Speaker
    private var activity: VoiceActivity
    private var recognizer: Recognizer?
    private var engine: AVAudioEngine?
    private var microphone: (feed: Feed, device: String?)?
    private var changeObserver: NSObjectProtocol?
    private var restarts: [TimeInterval] = []
    private var utterances: Task<Void, Never>?
    private var sequence = 0
    private var ending = false
    private var keep: [Any] = []
    private let opened = ProcessInfo.processInfo.systemUptime
    private var lastKeepalive = ProcessInfo.processInfo.systemUptime
    private var lastActivity = ProcessInfo.processInfo.systemUptime

    init(options: Options) {
        self.options = options
        self.activity = VoiceActivity(silenceSeconds: options.silenceSeconds)
        self.speaker = Speaker(volume: options.volume, rate: options.rate, voice: options.voice, locale: options.locale)
    }

    func run() async {
        watchParent()
        speaker.onEvent = { [weak self] event, fields in
            Wire.emit(event, fields)
            if event == "speak_finished" { self?.touch() }
        }
        do {
            if options.audioFile == nil { try await requireMicrophone() }
            let recognizer = try await Recognizer.make(locale: options.locale)
            self.recognizer = recognizer
            recognizer.onVolatile = { [weak self] in self?.partial() }
            recognizer.onFailure = { [weak self] message in self?.fail("ENGINE_FAILED", message, Self.exitEngine) }
            let feed = Feed(
                format: recognizer.format, input: recognizer.input,
                onLevel: { [weak self] level, start, duration in
                    DispatchQueue.main.async { MainActor.assumeIsolated { self?.heard(level, start, duration) } }
                },
                onFailure: { [weak self] message in
                    DispatchQueue.main.async {
                        MainActor.assumeIsolated { self?.fail("ENGINE_FAILED", message, Self.exitEngine) }
                    }
                })
            recognizer.start()
            var ready: [String: Any] = ["engine": "speech_transcriber", "on_device": true, "locale": recognizer.locale]
            if let path = options.audioFile {
                let reader = try fileReader(path, feed)
                ready["source"] = "file"
                Wire.emit("ready", ready)
                reader.start()
            } else {
                ready["echo_cancel"] = try openMicrophone(feed)
                ready["source"] = "microphone"
                ready["device"] = InputDevice.current()?.name ?? "unknown"
                Wire.emit("ready", ready)
            }
        } catch let error as HelperError {
            fail(error.code, error.message, error.code.hasPrefix("MICROPHONE") ? Self.exitPermission : Self.exitEngine)
        } catch {
            fail("ENGINE_FAILED", error.localizedDescription, Self.exitEngine)
        }
        readCommands()
        watchClock()
        watchSystem()
    }

    // MARK: - Permission

    /// The owner started this session, so macOS may ask once. A refusal is final: the helper
    /// reports it and exits, and never asks in a loop.
    private func requireMicrophone() async throws {
        guard !Permissions.screenLocked else {
            throw HelperError(code: "SCREEN_LOCKED", message: "the screen is locked; unlock it before starting a voice session")
        }
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized:
            return
        case .notDetermined:
            guard options.prompt else {
                throw HelperError(code: "MICROPHONE_NOT_DETERMINED", message: "microphone access has not been granted yet")
            }
            guard await AVCaptureDevice.requestAccess(for: .audio) else {
                throw HelperError(code: "MICROPHONE_DENIED", message: "microphone access was refused")
            }
        case .restricted:
            throw HelperError(code: "MICROPHONE_RESTRICTED", message: "microphone access is restricted on this Mac")
        case .denied:
            throw HelperError(code: "MICROPHONE_DENIED", message: "microphone access is denied")
        @unknown default:
            throw HelperError(code: "MICROPHONE_DENIED", message: "microphone access is not available")
        }
    }

    // MARK: - Audio sources

    /// Opens the default input device. Returns whether echo cancellation is active.
    private func openMicrophone(_ feed: Feed) throws -> Bool {
        var echoCancel = options.echoCancel
        while true {
            let engine = AVAudioEngine()
            if echoCancel {
                do { try engine.inputNode.setVoiceProcessingEnabled(true) } catch { echoCancel = false }
            }
            do {
                try capture(engine, feed)
            } catch let error as HelperError {
                // Some devices cannot run the voice-processing unit; plain capture still works.
                guard echoCancel, error.code == "MICROPHONE_FAILED" else { throw error }
                echoCancel = false
                continue
            }
            self.engine = engine
            microphone = (feed, InputDevice.current()?.name)
            changeObserver = NotificationCenter.default.addObserver(
                forName: .AVAudioEngineConfigurationChange, object: engine, queue: .main
            ) { [weak self] _ in
                MainActor.assumeIsolated { self?.deviceChanged() }
            }
            return echoCancel
        }
    }

    private func capture(_ engine: AVAudioEngine, _ feed: Feed) throws {
        let input = engine.inputNode
        let format = input.outputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0 else {
            throw HelperError(code: "NO_INPUT_DEVICE", message: "no microphone is connected")
        }
        engine.prepare()
        do {
            let frames = AVAudioFrameCount(format.sampleRate * Self.chunkSeconds)
            try input.installAudioTap(onBus: 0, bufferSize: frames, format: format) { buffer, _ in
                feed.push(AVAudioPCMBuffer(copying: buffer))
            }
            try engine.start()
        } catch {
            input.removeTap(onBus: 0)
            throw HelperError(
                code: "MICROPHONE_FAILED", message: "the microphone could not be opened: \(error.localizedDescription)")
        }
    }

    /// The engine stops itself when its device is reconfigured or goes away. The same device
    /// changing format (a Bluetooth headset switching to its microphone profile does this as it
    /// opens) is restarted on the same engine. A different device is never adopted silently, and
    /// a device that keeps changing is not chased: in both cases the session ends.
    private func deviceChanged() {
        guard !ending, let engine, let (feed, device) = microphone, !engine.isRunning else { return }
        engine.inputNode.removeTap(onBus: 0)
        let now = ProcessInfo.processInfo.systemUptime
        restarts = restarts.filter { now - $0 < Self.restartWindowSeconds } + [now]
        guard restarts.count <= Self.restartLimit, let device, InputDevice.current()?.name == device else {
            finish("device_changed")
        }
        feed.reformat()
        do {
            try capture(engine, feed)
            Wire.emit("device_restarted", ["count": restarts.count])
        } catch {
            finish("device_changed")
        }
    }

    private func closeMicrophone() {
        if let changeObserver { NotificationCenter.default.removeObserver(changeObserver) }
        changeObserver = nil
        engine?.inputNode.removeTap(onBus: 0)
        engine?.stop()
        engine = nil
    }

    /// File input runs the same level meter, voice-activity detection and recogniser as the
    /// microphone, without opening any audio device.
    private func fileReader(_ path: String, _ feed: Feed) throws -> Thread {
        let file: AVAudioFile
        do {
            file = try AVAudioFile(forReading: URL(fileURLWithPath: path))
        } catch {
            throw HelperError(code: "AUDIO_FILE_UNREADABLE", message: "cannot read the audio file: \(error.localizedDescription)")
        }
        let source = FileSource(file: file)
        let realtime = options.realtime
        let closing = options.silenceSeconds + 2 * Self.chunkSeconds
        return Thread { [weak self] in
            source.play(into: feed, realtime: realtime, closingSilence: closing)
            DispatchQueue.main.async { MainActor.assumeIsolated { self?.inputEnded(feed) } }
        }
    }

    private func inputEnded(_ feed: Feed) {
        let pending = utterances
        utterances = Task { [weak self] in
            await pending?.value
            feed.finish()
            Wire.emit("input_ended")
            if self?.options.exitAtEnd == true { self?.finish("input_ended") }
        }
    }

    // MARK: - Listening

    private func heard(_ level: Double, _ start: Double, _ duration: Double) {
        guard !ending, let recognizer else { return }
        if speaker.isSpeaking, !options.bargeIn {
            // Half duplex: nothing is heard while SUAR talks.
            activity.reset()
            return
        }
        switch activity.update(levelDb: level, start: start, duration: duration, guarded: speaker.isSpeaking) {
        case .none:
            return
        case .started(let at):
            touch()
            if speaker.stop(reason: "barge_in") { Wire.emit("barge_in") }
            recognizer.begin(at: at)
            Wire.emit("speech_started", ["at": at])
        case .ended(let began, let end):
            touch()
            let pending = utterances
            utterances = Task { [weak self] in
                await pending?.value
                let text = await recognizer.transcript(endingAt: end)
                self?.utterance(text, began, end)
            }
        }
    }

    private func partial() {
        guard activity.speaking, let text = recognizer?.hypothesis, !text.isEmpty else { return }
        Wire.emit("partial", ["text": text])
    }

    private func utterance(_ text: String, _ start: Double, _ end: Double) {
        guard !ending else { return }
        guard !text.isEmpty else {
            Wire.emit("speech_ended", ["recognised": false])
            return
        }
        sequence += 1
        Wire.emit("utterance", ["seq": sequence, "text": text, "start": start, "end": end])
    }

    // MARK: - Commands from the supervisor

    private func readCommands() {
        let thread = Thread { [weak self] in
            while let line = readLine(strippingNewline: true) {
                DispatchQueue.main.async { MainActor.assumeIsolated { self?.command(line) } }
            }
            DispatchQueue.main.async { MainActor.assumeIsolated { self?.finish("stdin_closed") } }
        }
        thread.start()
    }

    private func command(_ line: String) {
        lastKeepalive = ProcessInfo.processInfo.systemUptime
        guard let data = line.data(using: .utf8),
            let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
            let name = object["cmd"] as? String
        else {
            Wire.emit("error", ["code": "BAD_COMMAND", "message": "a command line was not understood", "fatal": false])
            return
        }
        switch name {
        case "keepalive":
            return
        case "speak":
            guard let id = object["id"] as? String, let text = object["text"] as? String, !text.isEmpty else {
                Wire.emit("error", ["code": "BAD_COMMAND", "message": "speak needs id and text", "fatal": false])
                return
            }
            touch()
            if activity.speaking {
                // The owner is mid-sentence: do not talk over them.
                Wire.emit("speak_finished", ["id": id, "completed": false, "reason": "owner_speaking"])
            } else {
                speaker.speak(id: id, text: String(text.prefix(Self.sentenceLimit)))
            }
        case "stop_speaking":
            speaker.stop(reason: "stopped")
        case "stop":
            finish("stop")
        default:
            Wire.emit("error", ["code": "BAD_COMMAND", "message": "unknown command", "fatal": false])
        }
    }

    // MARK: - Reasons to end

    private func touch() {
        lastActivity = ProcessInfo.processInfo.systemUptime
    }

    private func watchParent() {
        guard parent > 1 else { finish("parent_exit") }
        let source = DispatchSource.makeProcessSource(identifier: parent, eventMask: .exit, queue: .main)
        source.setEventHandler { [weak self] in MainActor.assumeIsolated { self?.finish("parent_exit") } }
        source.resume()
        keep.append(source)
    }

    private func watchClock() {
        // Setup (a permission prompt, a model load) is not the supervisor's silence.
        lastKeepalive = ProcessInfo.processInfo.systemUptime
        lastActivity = lastKeepalive
        let timer = DispatchSource.makeTimerSource(queue: .main)
        timer.schedule(deadline: .now() + Self.watchSeconds, repeating: Self.watchSeconds)
        timer.setEventHandler { [weak self] in MainActor.assumeIsolated { self?.checkClock() } }
        timer.resume()
        keep.append(timer)
    }

    private func checkClock() {
        let now = ProcessInfo.processInfo.systemUptime
        if getppid() != parent {
            finish("parent_exit")
        } else if now - lastKeepalive > options.keepaliveSeconds {
            finish("supervisor_silent")
        } else if now - lastActivity > options.idleSeconds, !speaker.isSpeaking {
            finish("timeout")
        } else if now - opened > options.maxSeconds {
            finish("max_duration")
        }
    }

    private func watchSystem() {
        let workspace = NSWorkspace.shared.notificationCenter
        let reasons: [(NotificationCenter, Notification.Name, String)] = [
            (workspace, NSWorkspace.willSleepNotification, "sleep"),
            (workspace, NSWorkspace.sessionDidResignActiveNotification, "user_switched"),
            (DistributedNotificationCenter.default(), Notification.Name("com.apple.screenIsLocked"), "screen_locked"),
        ]
        for (center, name, reason) in reasons {
            keep.append(
                center.addObserver(forName: name, object: nil, queue: .main) { [weak self] _ in
                    MainActor.assumeIsolated { self?.finish(reason) }
                })
        }
    }

    private func fail(_ code: String, _ message: String, _ exitCode: Int32) -> Never {
        Wire.emit("error", ["code": code, "message": message, "fatal": true])
        finish("error", exitCode: exitCode)
    }

    /// Closes the device first, then says so, then exits.
    private func finish(_ reason: String, exitCode: Int32 = 0) -> Never {
        ending = true
        closeMicrophone()
        speaker.stop(reason: "session_ended")
        recognizer?.stop()
        Wire.emit("ended", ["reason": reason])
        exit(exitCode)
    }
}

/// Reads an audio file in small chunks on its own thread.
final class FileSource: @unchecked Sendable {
    private let file: AVAudioFile

    init(file: AVAudioFile) {
        self.file = file
    }

    func play(into feed: Feed, realtime: Bool, closingSilence: Double) {
        let format = file.processingFormat
        let chunk = AVAudioFrameCount(format.sampleRate * Session.chunkSeconds)
        while file.framePosition < file.length, let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: chunk) {
            guard (try? file.read(into: buffer, frameCount: chunk)) != nil, buffer.frameLength > 0 else { break }
            feed.push(buffer)
            if realtime { Thread.sleep(forTimeInterval: Session.chunkSeconds) }
        }
        // A file ends abruptly; a pause closes its last utterance the way it would on a microphone.
        var silence = 0.0
        while silence < closingSilence, let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: chunk) {
            buffer.frameLength = chunk
            feed.push(buffer)
            silence += Session.chunkSeconds
            if realtime { Thread.sleep(forTimeInterval: Session.chunkSeconds) }
        }
    }
}
