// Shared plumbing for the media helper: arguments, JSON output, limits.
//
// The helper is a plain command-line program. It reads one file named on the command line,
// never the network, and writes one JSON document to stdout. Long results are appended as JSON
// lines to the file given by --out, so the supervisor can checkpoint while the helper runs.

import Foundation

struct Failure: Error {
    let code: String
    let message: String
}

func printJSON(_ value: [String: Any], to handle: FileHandle) {
    let data =
        (try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys]))
        ?? Data("{\"error\":\"INTERNAL\"}".utf8)
    handle.write(data)
    handle.write(Data("\n".utf8))
}

func exitWith(_ failure: Failure) -> Never {
    printJSON(["error": failure.code, "message": failure.message], to: FileHandle.standardError)
    exit(1)
}

/// `command file --key value ...`. Every option must be known to the command.
struct Arguments {
    let command: String
    let path: String
    private let options: [String: String]

    init(_ raw: [String], allowed: [String: Set<String>]) throws {
        guard raw.count >= 3, let known = allowed[raw[1]] else {
            throw Failure(code: "USAGE", message: "usage: suar-media COMMAND FILE [--option value]")
        }
        command = raw[1]
        path = raw[2]
        var found: [String: String] = [:]
        var index = 3
        while index < raw.count {
            let name = raw[index]
            guard name.hasPrefix("--"), known.contains(String(name.dropFirst(2))),
                index + 1 < raw.count
            else {
                throw Failure(code: "USAGE", message: "unknown or incomplete option \(name)")
            }
            found[String(name.dropFirst(2))] = raw[index + 1]
            index += 2
        }
        options = found
    }

    func text(_ name: String) -> String? { options[name] }

    func integer(_ name: String, default fallback: Int, in range: ClosedRange<Int>) throws -> Int {
        guard let raw = options[name] else { return fallback }
        guard let value = Int(raw), range.contains(value) else {
            throw Failure(code: "USAGE", message: "--\(name) must be in \(range)")
        }
        return value
    }
}

/// Appends JSON lines to the checkpoint file. Each line is written and flushed whole.
final class LineWriter: @unchecked Sendable {
    private let handle: FileHandle?
    private let lock = NSLock()

    init(path: String?) throws {
        guard let path else {
            handle = nil
            return
        }
        // A plain open: Foundation's atomic create goes through a temporary folder elsewhere,
        // which the sandbox this helper runs in does not allow.
        let descriptor = open(path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard descriptor >= 0 else {
            throw Failure(code: "USAGE", message: "cannot create the --out file")
        }
        handle = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
    }

    func write(_ value: [String: Any]) {
        guard let handle else { return }
        lock.lock()
        defer { lock.unlock() }
        printJSON(value, to: handle)
    }
}

func footprintBytes() -> UInt64 {
    var usage = rusage_info_v4()
    let status = withUnsafeMutablePointer(to: &usage) { pointer in
        pointer.withMemoryRebound(to: rusage_info_t?.self, capacity: 1) {
            proc_pid_rusage(getpid(), RUSAGE_INFO_V4, $0)
        }
    }
    return status == 0 ? usage.ri_phys_footprint : 0
}

/// Ends the process when its memory footprint passes the ceiling. A decoder fed a hostile file
/// cannot be trusted to stay small, so the check runs on its own queue.
final class MemoryWatchdog {
    private let timer: DispatchSourceTimer

    init(ceilingMB: Int) {
        let ceiling = UInt64(ceilingMB) * 1024 * 1024
        timer = DispatchSource.makeTimerSource(queue: DispatchQueue.global(qos: .userInitiated))
        timer.schedule(deadline: .now(), repeating: .milliseconds(100))
        timer.setEventHandler {
            let used = footprintBytes()
            if used > ceiling {
                exitWith(
                    Failure(
                        code: "MEMORY_CEILING",
                        message: "stopped at \(used / 1_048_576) MB, above the \(ceilingMB) MB ceiling"))
            }
        }
        timer.resume()
    }
}

/// The Mac is hot enough that long work should pause (R16).
func tooHot() -> Bool {
    let state = ProcessInfo.processInfo.thermalState
    return state == .serious || state == .critical
}

func milliseconds(_ seconds: Double) -> Int {
    seconds.isFinite ? max(0, Int((seconds * 1000).rounded())) : 0
}

func fourCharacters(_ code: UInt32) -> String {
    let bytes = [24, 16, 8, 0].map { UInt8((code >> UInt32($0)) & 0xff) }
    let text = String(bytes: bytes, encoding: .ascii) ?? ""
    let printable = text.allSatisfy { $0.isASCII && ($0.isLetter || $0.isNumber || $0 == " " || $0 == ".") }
    return printable ? text.trimmingCharacters(in: .whitespaces) : String(format: "0x%08x", code)
}
