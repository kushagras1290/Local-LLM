import Foundation
import Speech

// suar-voice: SUAR's only process that can open the microphone, and only in `session`.
//
//   suar-voice status  [--locale L] [--own-identity]      one JSON document; never prompts
//   suar-voice session [options]                          line-delimited JSON events until it ends
//   suar-voice install-model [--locale L]                 owner-run: fetch Apple's on-device model
//
// `session --audio-file F` recognises a file through the same pipeline without any audio device.

let usage = "usage: suar-voice status|session|install-model [options]"
let arguments = Array(CommandLine.arguments.dropFirst())
guard let command = arguments.first else { Wire.fail("USAGE", usage) }
let options: Options
do {
    options = try Options(Array(arguments.dropFirst()))
} catch let error as UsageError {
    Wire.fail("USAGE", error.message)
} catch {
    Wire.fail("USAGE", usage)
}
if options.ownIdentity { Identity.becomeOwn() }
// A vanished supervisor must surface as a failed write, not as a signal that skips cleanup.
signal(SIGPIPE, SIG_IGN)
// Held for the life of the process: the session's own callbacks only hold it weakly.
var session: Session?

switch command {
case "status":
    Task { @MainActor in
        Wire.document(await Permissions.report(locale: options.locale))
        exit(0)
    }
case "session":
    let started = Session(options: options)
    session = started
    Task { @MainActor in await started.run() }
case "install-model":
    Task { @MainActor in
        guard let locale = await SpeechTranscriber.supportedLocale(equivalentTo: Locale(identifier: options.locale)) else {
            Wire.fail("SPEECH_LOCALE_UNSUPPORTED", "no on-device speech model exists for \(options.locale)")
        }
        let transcriber = SpeechTranscriber(locale: locale, preset: .transcription)
        do {
            let request = try await AssetInventory.assetInstallationRequest(supporting: [transcriber])
            try await request?.downloadAndInstall()
            Wire.document(["locale": locale.identifier, "installed": true, "downloaded": request != nil])
            exit(0)
        } catch {
            Wire.fail("SPEECH_MODEL_MISSING", "the model could not be installed: \(error.localizedDescription)")
        }
    }
default:
    Wire.fail("USAGE", usage)
}
RunLoop.main.run()
