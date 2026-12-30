// suar-media: inspect media, transcribe speech, sample frames, read PDFs and images.
//
//   suar-media inspect FILE
//   suar-media captions FILE --out LINES
//   suar-media transcribe FILE --locale en-US --start-ms 0 --max-ms N --out LINES
//   suar-media frames FILE --start-ms 0 --interval-ms 2000 --max-scenes 120 --out LINES
//   suar-media pdf FILE --first-page 1 --max-pages 500 --out LINES
//   suar-media ocr FILE
//   suar-media speech -
//
// One JSON document on stdout; on failure a JSON error on stderr and a non-zero exit. The
// commands are fixed: nothing from the input file or the caller is ever evaluated.

import Foundation

let limits: Set<String> = ["max-memory-mb"]
let commands: [String: Set<String>] = [
    "inspect": limits,
    "captions": limits.union(["max-cues", "out"]),
    "transcribe": limits.union(["locale", "start-ms", "max-ms", "out"]),
    "frames": limits.union(["start-ms", "interval-ms", "max-scenes", "max-side", "languages", "out"]),
    "pdf": limits.union(["first-page", "max-pages", "max-pixels", "ocr", "languages", "out"]),
    "ocr": limits.union(["max-pixels", "languages"]),
    "speech": limits,
]

do {
    let arguments = try Arguments(CommandLine.arguments, allowed: commands)
    let ceiling = try arguments.integer("max-memory-mb", default: 2048, in: 1...65536)
    let watchdog = MemoryWatchdog(ceilingMB: ceiling)
    let result: [String: Any]
    switch arguments.command {
    case "inspect": result = try await inspect(arguments)
    case "captions": result = try await readCaptions(arguments)
    case "transcribe": result = try await transcribe(arguments)
    case "frames": result = try await sampleFrames(arguments)
    case "pdf": result = try readPdf(arguments)
    case "ocr": result = try recognizeImage(arguments)
    default: result = await speechStatus(arguments)
    }
    withExtendedLifetime(watchdog) {
        printJSON(result, to: FileHandle.standardOutput)
    }
} catch let failure as Failure {
    exitWith(failure)
} catch {
    exitWith(Failure(code: "HELPER_FAILED", message: "the media helper failed: \(type(of: error))"))
}
