import Foundation

/// Line-delimited JSON on stdout: one object per line, never interleaved.
///
/// A failed write means the supervisor is gone. The helper then exits at once, because nobody
/// is left who could see or stop a live microphone.
enum Wire {
    static let exitParentGone: Int32 = 5
    private static let lock = NSLock()

    static func emit(_ event: String, _ fields: [String: Any] = [:]) {
        var object = fields
        object["event"] = event
        write(object, to: STDOUT_FILENO)
    }

    static func document(_ object: [String: Any]) {
        write(object, to: STDOUT_FILENO)
    }

    /// One-shot commands report failure as a JSON error on stderr and a non-zero exit.
    static func fail(_ code: String, _ message: String, exitCode: Int32 = 1) -> Never {
        write(["error": ["code": code, "message": message]], to: STDERR_FILENO)
        exit(exitCode)
    }

    private static func write(_ object: [String: Any], to descriptor: Int32) {
        guard
            var data = try? JSONSerialization.data(
                withJSONObject: object, options: [.sortedKeys, .withoutEscapingSlashes])
        else { return }
        data.append(0x0A)
        lock.lock()
        defer { lock.unlock() }
        var offset = 0
        while offset < data.count {
            let written = data.withUnsafeBytes { bytes in
                Darwin.write(descriptor, bytes.baseAddress! + offset, data.count - offset)
            }
            if written < 0 {
                if errno == EINTR { continue }
                exit(exitParentGone)
            }
            offset += written
        }
    }
}

struct UsageError: Error {
    let message: String
}

/// Command-line options. Every value is validated here; nothing is evaluated later.
struct Options {
    var locale = "en-US"
    var audioFile: String?
    var realtime = false
    var exitAtEnd = false
    var volume: Float = 1.0
    var rate: Float?
    var voice: String?
    var silenceSeconds = 0.9
    var keepaliveSeconds = 10.0
    var idleSeconds = 330.0
    var maxSeconds = 4 * 3600.0
    var prompt = true
    var bargeIn = true
    var echoCancel = true
    var ownIdentity = false

    init(_ arguments: [String]) throws {
        var rest = arguments[...]
        func value(_ flag: String) throws -> String {
            guard let next = rest.popFirst() else { throw UsageError(message: "\(flag) needs a value") }
            return next
        }
        func number(_ flag: String, _ range: ClosedRange<Double>) throws -> Double {
            guard let parsed = Double(try value(flag)), range.contains(parsed) else {
                throw UsageError(message: "\(flag) must be a number in \(range)")
            }
            return parsed
        }
        while let flag = rest.popFirst() {
            switch flag {
            case "--locale": locale = try value(flag)
            case "--audio-file": audioFile = try value(flag)
            case "--realtime": realtime = true
            case "--exit-at-end": exitAtEnd = true
            case "--volume": volume = Float(try number(flag, 0...1))
            case "--rate": rate = Float(try number(flag, 0...1))
            case "--voice": voice = try value(flag)
            case "--silence-ms": silenceSeconds = try number(flag, 200...5000) / 1000
            case "--keepalive-seconds": keepaliveSeconds = try number(flag, 1...600)
            case "--idle-seconds": idleSeconds = try number(flag, 1...86400)
            case "--max-seconds": maxSeconds = try number(flag, 1...86400)
            case "--no-prompt": prompt = false
            case "--no-barge-in": bargeIn = false
            case "--no-echo-cancel": echoCancel = false
            case "--own-identity": ownIdentity = true
            default: throw UsageError(message: "unknown option \(flag)")
            }
        }
        guard locale.range(of: "^[A-Za-z]{2,3}([_-][A-Za-z0-9]{2,8}){0,2}$", options: .regularExpression) != nil
        else { throw UsageError(message: "--locale must look like en-US") }
    }
}
