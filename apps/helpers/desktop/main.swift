// suar-desktop: applications, Accessibility and one-shot screen capture for the supervisor.
//
//     suar-desktop status | apps
//     suar-desktop locate | open | tree | act | capture | ocr --request FILE
//     suar-desktop request accessibility | screen_recording     (the owner's command only)

import Foundation

let requestCommands: Set<String> = ["locate", "open", "tree", "act", "capture", "ocr"]
let promptable: Set<String> = ["accessibility", "screen_recording"]

@MainActor
func dispatch(_ arguments: [String]) async throws -> [String: Any] {
    let usage = HelperError(
        code: "USAGE", message: "usage: suar-desktop COMMAND [--request FILE]")
    guard arguments.count >= 2 else { throw usage }
    let command = arguments[1]
    let fixturePath = ProcessInfo.processInfo.environment[fixtureEnvironment]
    let desktop: any Desktop =
        try fixturePath.map { try FixtureDesktop(path: $0) } ?? LiveDesktop()
    var request = Request(fields: [:])
    if requestCommands.contains(command) {
        guard arguments.count == 4, arguments[2] == "--request" else { throw usage }
        request = try Request.load(path: arguments[3])
    } else if command == "request" {
        guard arguments.count == 3, promptable.contains(arguments[2]) else { throw usage }
    } else {
        guard arguments.count == 2 else { throw usage }
    }
    desktop.note(["event": "command", "name": command])
    switch command {
    case "status": return statusCommand(desktop, fixture: fixturePath != nil)
    case "apps": return appsCommand(desktop)
    case "locate": return try locateCommand(desktop, request)
    case "open": return try await openCommand(desktop, request)
    case "tree": return try treeCommand(desktop, request)
    case "act": return try await actCommand(desktop, request)
    case "capture": return try await captureCommand(desktop, request)
    case "ocr": return try ocrCommand(request)
    case "request":
        return ["requested": arguments[2], "granted": desktop.requestPermission(arguments[2])]
    default: throw usage
    }
}

let exitStatus: Int32
do {
    let result = try await dispatch(CommandLine.arguments)
    FileHandle.standardOutput.write(encode(result))
    exitStatus = 0
} catch let error as HelperError {
    FileHandle.standardError.write(encode(describe(error)))
    exitStatus = error.exitCode
} catch {
    let wrapped = HelperError(code: "INTERNAL", message: "unexpected failure")
    FileHandle.standardError.write(encode(describe(wrapped)))
    exitStatus = wrapped.exitCode
}
exit(exitStatus)
