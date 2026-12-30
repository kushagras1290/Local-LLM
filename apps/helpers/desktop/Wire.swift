// The JSON contract between the supervisor and this helper (C06). One command per process:
// arguments in, one JSON document on stdout, or a JSON error on stderr with a non-zero exit.

import Foundation

let contractVersion = 1
let helperIdentifier = "com.suar.helper.desktop"
let maxRequestBytes = 1 << 20

/// Whether a command that did not succeed can have changed anything.
enum Performed: String {
    case no
    case unknown
}

struct HelperError: Error {
    let code: String
    let message: String
    var performed: Performed = .no
    var details: [String: String] = [:]

    var exitCode: Int32 {
        switch code {
        case "INVALID_REQUEST", "USAGE": return 2
        case "INTERNAL": return 1
        default: return performed == .unknown ? 4 : 3
        }
    }

    static func invalid(_ message: String) -> HelperError {
        HelperError(code: "INVALID_REQUEST", message: message)
    }
}

func encode(_ object: [String: Any]) -> Data {
    let options: JSONSerialization.WritingOptions = [.sortedKeys, .withoutEscapingSlashes]
    guard JSONSerialization.isValidJSONObject(object),
        let data = try? JSONSerialization.data(withJSONObject: object, options: options)
    else {
        return Data("{\"error\":\"INTERNAL\",\"message\":\"result is not JSON\"}".utf8)
    }
    return data
}

func describe(_ error: HelperError) -> [String: Any] {
    var body: [String: Any] = [
        "error": error.code,
        "message": error.message,
        "performed": error.performed.rawValue,
    ]
    if !error.details.isEmpty {
        body["details"] = error.details
    }
    return body
}

/// A parsed request with typed, bounded accessors. Anything unexpected is INVALID_REQUEST.
struct Request {
    let fields: [String: Any]

    static func load(path: String) throws -> Request {
        guard let data = FileManager.default.contents(atPath: path) else {
            throw HelperError.invalid("cannot read the request file")
        }
        guard data.count <= maxRequestBytes else {
            throw HelperError.invalid("the request is too large")
        }
        guard let parsed = try? JSONSerialization.jsonObject(with: data),
            let fields = parsed as? [String: Any]
        else {
            throw HelperError.invalid("the request is not a JSON object")
        }
        return Request(fields: fields)
    }

    func string(_ key: String) throws -> String {
        guard let value = fields[key] as? String else {
            throw HelperError.invalid("\(key) must be a string")
        }
        return value
    }

    func optionalString(_ key: String) throws -> String? {
        if fields[key] == nil || fields[key] is NSNull { return nil }
        return try string(key)
    }

    func int(_ key: String) throws -> Int {
        // JSON true/false are NSNumber too; a boolean is never a valid count or identifier.
        guard let number = fields[key] as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
            let value = Int(exactly: number.doubleValue)
        else {
            throw HelperError.invalid("\(key) must be an integer")
        }
        return value
    }

    func optionalInt(_ key: String) throws -> Int? {
        if fields[key] == nil || fields[key] is NSNull { return nil }
        return try int(key)
    }

    func int(_ key: String, default fallback: Int, in range: ClosedRange<Int>) throws -> Int {
        guard let value = try optionalInt(key) else { return fallback }
        guard range.contains(value) else {
            throw HelperError.invalid("\(key) must be between \(range.lowerBound) and \(range.upperBound)")
        }
        return value
    }

    func bool(_ key: String, default fallback: Bool) throws -> Bool {
        if fields[key] == nil || fields[key] is NSNull { return fallback }
        guard let number = fields[key] as? NSNumber, CFGetTypeID(number) == CFBooleanGetTypeID()
        else {
            throw HelperError.invalid("\(key) must be true or false")
        }
        return number.boolValue
    }

    func strings(_ key: String) throws -> [String] {
        if fields[key] == nil || fields[key] is NSNull { return [] }
        guard let values = fields[key] as? [String] else {
            throw HelperError.invalid("\(key) must be a list of strings")
        }
        return values
    }

    func optionalStrings(_ key: String) throws -> [String]? {
        if fields[key] == nil || fields[key] is NSNull { return nil }
        return try strings(key)
    }

    func object(_ key: String) throws -> Request {
        guard let value = fields[key] as? [String: Any] else {
            throw HelperError.invalid("\(key) must be an object")
        }
        return Request(fields: value)
    }

    func optionalObject(_ key: String) throws -> Request? {
        if fields[key] == nil || fields[key] is NSNull { return nil }
        return try object(key)
    }
}

func isoTimestamp(_ date: Date) -> String {
    let formatter = ISO8601DateFormatter()
    formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    return formatter.string(from: date)
}

func rectangle(_ rect: CGRect) -> [Int] {
    [rect.origin.x, rect.origin.y, rect.size.width, rect.size.height].map { Int($0.rounded()) }
}
