import AVFoundation
import CoreAudio
import CoreGraphics
import Speech

/// Whose permission the helper uses.
///
/// macOS attributes a microphone request to the "responsible" process, normally whatever app
/// started the chain (Terminal, or Python under launchd). With `--own-identity` the helper
/// re-executes itself as its own responsible process, so the request, the prompt and the row in
/// System Settings name this helper and nothing else. It asks for its own permission; it does not
/// borrow or bypass anyone's.
enum Identity {
    private static let marker = "SUAR_VOICE_OWN_IDENTITY"
    private typealias Disclaim = @convention(c) (UnsafeMutablePointer<posix_spawnattr_t?>, Int32) -> Int32

    static var isOwn: Bool { ProcessInfo.processInfo.environment[marker] != nil }

    static func becomeOwn() {
        guard !isOwn else { return }
        let global = UnsafeMutableRawPointer(bitPattern: -2)  // RTLD_DEFAULT
        guard let symbol = dlsym(global, "responsibility_spawnattrs_setdisclaim"),
            let path = Bundle.main.executablePath
        else { Wire.fail("IDENTITY_UNAVAILABLE", "this macOS cannot start the helper under its own identity") }
        let disclaim = unsafeBitCast(symbol, to: Disclaim.self)
        var attributes: posix_spawnattr_t?
        posix_spawnattr_init(&attributes)
        posix_spawnattr_setflags(&attributes, Int16(POSIX_SPAWN_SETEXEC))
        guard disclaim(&attributes, 1) == 0 else {
            Wire.fail("IDENTITY_UNAVAILABLE", "could not take responsibility for the helper's own permissions")
        }
        var environment = ProcessInfo.processInfo.environment
        environment[marker] = "1"
        let argv: [UnsafeMutablePointer<CChar>?] = CommandLine.arguments.map { strdup($0) } + [nil]
        let envp: [UnsafeMutablePointer<CChar>?] = environment.map { strdup("\($0.key)=\($0.value)") } + [nil]
        var pid: pid_t = 0
        // With SETEXEC this replaces the process image and returns only on failure.
        let code = posix_spawn(&pid, path, nil, &attributes, argv, envp)
        Wire.fail("IDENTITY_UNAVAILABLE", "re-exec failed: \(String(cString: strerror(code)))")
    }
}

enum Permissions {
    static func name(_ status: AVAuthorizationStatus) -> String {
        switch status {
        case .authorized: "authorized"
        case .denied: "denied"
        case .restricted: "restricted"
        case .notDetermined: "not_determined"
        @unknown default: "unknown"
        }
    }

    static func name(_ status: SFSpeechRecognizerAuthorizationStatus) -> String {
        switch status {
        case .authorized: "authorized"
        case .denied: "denied"
        case .restricted: "restricted"
        case .notDetermined: "not_determined"
        @unknown default: "unknown"
        }
    }

    static var screenLocked: Bool {
        guard let session = CGSessionCopyCurrentDictionary() as? [String: Any] else { return false }
        return session["CGSSessionScreenIsLocked"] as? Bool ?? false
    }

    /// Reads permission and engine state. Never requests anything, so it can never prompt.
    static func report(locale: String) async -> [String: Any] {
        let wanted = Locale(identifier: locale)
        let supported = await SpeechTranscriber.supportedLocale(equivalentTo: wanted)
        let installed = await SpeechTranscriber.installedLocales.map(\.identifier)
        let device = InputDevice.current()
        return [
            "microphone": name(AVCaptureDevice.authorizationStatus(for: .audio)),
            // Informational: the on-device transcriber does not use this permission.
            "speech_recognition": name(SFSpeechRecognizer.authorizationStatus()),
            "identity": Identity.isOwn ? "helper" : "launcher",
            "engine": [
                "name": "speech_transcriber",
                "on_device": true,
                "available": SpeechTranscriber.isAvailable,
                "locale": supported?.identifier ?? NSNull(),
                "model_installed": supported.map { installed.contains($0.identifier) } ?? false,
            ] as [String: Any],
            "input_device": [
                "name": device?.name ?? NSNull(),
                "in_use": device?.inUse ?? false,
            ] as [String: Any],
            "screen_locked": screenLocked,
            "tts_voices": AVSpeechSynthesisVoice.speechVoices().count,
            "os": ProcessInfo.processInfo.operatingSystemVersionString,
        ]
    }
}

/// The default input device, read through Core Audio properties that need no permission.
struct InputDevice {
    let name: String
    /// True while any process on this Mac has the device open.
    let inUse: Bool

    static func current() -> InputDevice? {
        var device = AudioDeviceID(0)
        var size = UInt32(MemoryLayout<AudioDeviceID>.size)
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultInputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain)
        let system = AudioObjectID(kAudioObjectSystemObject)
        guard AudioObjectGetPropertyData(system, &address, 0, nil, &size, &device) == noErr,
            device != kAudioObjectUnknown
        else { return nil }
        var running = UInt32(0)
        size = UInt32(MemoryLayout<UInt32>.size)
        address.mSelector = kAudioDevicePropertyDeviceIsRunningSomewhere
        let inUse = AudioObjectGetPropertyData(device, &address, 0, nil, &size, &running) == noErr && running != 0
        var label: Unmanaged<CFString>?
        size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
        address.mSelector = kAudioObjectPropertyName
        let status = withUnsafeMutablePointer(to: &label) {
            AudioObjectGetPropertyData(device, &address, 0, nil, &size, $0)
        }
        let name = status == noErr ? (label?.takeRetainedValue() as String?) ?? "unknown" : "unknown"
        return InputDevice(name: name, inUse: inUse)
    }
}
